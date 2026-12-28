#!/usr/bin/env python3
"""Acceptance tests for the tm binary. Usage: python3 tests/acceptance.py build/tm"""
import csv
import io
import json
import os
import re
import resource
import shlex
import shutil
import signal
import statistics
import subprocess
import sys
import tempfile
import time
import unittest

BIN = os.path.abspath(sys.argv[1]) if len(sys.argv) > 1 else os.path.abspath("build/tm")
MISSING_BIN = f"tm binary missing: {BIN} (build with: blood build tm.main -o build/tm)"


def run_tm(args, data=None, timeout=10):
    return subprocess.run(
        [BIN, *args],
        input=data,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=timeout,
    )


class TmAcceptance(unittest.TestCase):
    def parse_json(self, proc):
        try:
            return json.loads(proc.stderr.decode("utf-8"))
        except Exception as exc:
            self.fail(f"stderr was not JSON report ({exc}): {proc.stderr!r}")

    def test_json_exit_7(self):
        proc = run_tm(["--format=json", "--", "sh", "-c", "exit 7"])
        self.assertEqual(proc.returncode, 7)
        self.assertEqual(proc.stdout, b"")
        report = self.parse_json(proc)
        self.assertEqual(report["command"], ["sh", "-c", "exit 7"])
        self.assertEqual(report["exit_status"], 7)
        self.assertIsNone(report["signal"])
        self.assertGreater(report["real_ns"], 0)
        self.assertGreaterEqual(report["user_ns"], 0)
        self.assertGreaterEqual(report["sys_ns"], 0)
        self.assertGreater(report["maxrss_kb"], 0)
        self.assertEqual(report["page_size"], os.sysconf("SC_PAGE_SIZE"))
        self.assertNotIn("instructions_scope", report)
        for key in ("instructions_user", "instructions_kernel"):
            if report[key] is not None:
                self.assertIsInstance(report[key], int)
                self.assertGreater(report[key], 0)
        self._check_runqueue(report["runqueue"])
        gpu = report["gpu"]
        if gpu is not None:
            self.assertIs(gpu["sampled"], True)
            self.assertIsInstance(gpu["engine_busy_ns"], dict)
        energy = report["energy"]
        if energy is not None:
            self.assertEqual(set(energy.keys()), {"pkg_joules", "scope"})
            self.assertEqual(energy["scope"], "package")
            self.assertIsInstance(energy["pkg_joules"], (int, float))
            self.assertGreaterEqual(energy["pkg_joules"], 0)

    def test_exec_failure_enoent(self):
        command = "definitely-missing-tm-command-xyz"
        proc = run_tm([command])
        self.assertEqual(proc.returncode, 127)
        self.assertEqual(proc.stdout, b"")
        err = proc.stderr.decode("utf-8")
        self.assertTrue(
            err.startswith(f"tm: cannot run {command}: No such file or directory"),
            err,
        )
        self.assertNotIn("{", err)
        self.assertNotIn("\tCommand being timed", err)

    def test_exec_failure_eacces(self):
        with tempfile.NamedTemporaryFile("w", delete=False) as f:
            f.write("#!/bin/sh\necho hi\n")
            path = f.name
        try:
            os.chmod(path, 0o644)
            proc = run_tm([path])
            self.assertEqual(proc.returncode, 126)
            self.assertEqual(proc.stdout, b"")
            err = proc.stderr.decode("utf-8")
            self.assertTrue(
                err.startswith(f"tm: cannot run {path}: Permission denied"), err
            )
            self.assertNotIn("{", err)
            self.assertNotIn("\tCommand being timed", err)
        finally:
            os.unlink(path)

    def test_true_normal_report(self):
        proc = run_tm(["--format=json", "--", "/bin/true"])
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout, b"")
        report = self.parse_json(proc)
        self.assertEqual(report["exit_status"], 0)
        self.assertIsNone(report["signal"])
        self.assertGreater(report["maxrss_kb"], 0)

    def test_inherited_sigchld_ignore(self):
        proc = subprocess.run(
            [
                "/bin/sh", "-c", 'trap "" CHLD; exec "$@"', "sh",
                BIN, "--format=json", "--", "/bin/true",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=10,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout, b"")
        report = self.parse_json(proc)
        self.assertEqual(report["exit_status"], 0)
        self.assertIsNone(report["signal"])

    def test_child_inherits_default_sigpipe(self):
        proc = run_tm(["--format=json", "--", "/bin/sh", "-c", "kill -PIPE $$"])
        self.assertEqual(proc.returncode, 141, proc.stderr)
        self.assertEqual(proc.stdout, b"")
        report = self.parse_json(proc)
        self.assertEqual(report["exit_status"], 141)
        self.assertEqual(report["signal"], 13)

    def test_stdio_passthrough(self):
        payload = bytes(range(256)) * 256
        marker = b"child-err-marker\x00\xff"
        script = (
            "import sys\n"
            "d = sys.stdin.buffer.read()\n"
            "sys.stdout.buffer.write(d)\n"
            "sys.stdout.buffer.flush()\n"
            "sys.stderr.buffer.write(b'child-err-marker\\x00\\xff')\n"
            "sys.stderr.buffer.flush()\n"
        )
        proc = run_tm(
            ["--format=json", "--", sys.executable, "-c", script], data=payload
        )
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout, payload)
        self.assertTrue(proc.stderr.startswith(marker), proc.stderr[:80])
        report = json.loads(proc.stderr[len(marker):].decode("utf-8"))
        self.assertEqual(report["exit_status"], 0)
        self.assertEqual(report["command"][0], sys.executable)
        self.assertNotIn(b'"command"', proc.stdout)

    def test_signal_death_segv(self):
        proc = run_tm(["--format=json", "--", "sh", "-c", "kill -SEGV $$"])
        self.assertEqual(proc.returncode, 139)
        report = self.parse_json(proc)
        self.assertEqual(report["exit_status"], 139)
        self.assertEqual(report["signal"], 11)

    def test_exit_139_normal(self):
        proc = run_tm(["--format=json", "--", "sh", "-c", "exit 139"])
        self.assertEqual(proc.returncode, 139)
        report = self.parse_json(proc)
        self.assertEqual(report["exit_status"], 139)
        self.assertIsNone(report["signal"])

    def _cpu_workload(self):
        return [
            sys.executable,
            "-c",
            "s = 0\nfor i in range(500000): s += i\n",
        ]

    def _perf_stat(self, perf, cmd, event="instructions"):
        proc = subprocess.run(
            [perf, "stat", "-x,", "-e", event, "--", *cmd],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=30,
        )
        if proc.returncode != 0:
            return None
        for line in proc.stderr.decode("utf-8", "replace").splitlines():
            parts = line.split(",")
            if len(parts) >= 3 and parts[2].strip() == event:
                try:
                    return int(parts[0].strip().replace(" ", ""))
                except ValueError:
                    return None
        return None

    def test_instructions_split(self):
        cmd = self._cpu_workload()
        proc = run_tm(["--format=json", "--", *cmd], timeout=30)
        self.assertEqual(proc.returncode, 0)
        report = self.parse_json(proc)
        self.assertNotIn("instructions_scope", report)
        user = report["instructions_user"]
        kernel = report["instructions_kernel"]
        if user is None and kernel is None:
            return
        total = 0
        if user is not None:
            self.assertIsInstance(user, int)
            self.assertGreater(user, 0)
            total += user
        if kernel is not None:
            self.assertIsInstance(kernel, int)
            self.assertGreater(kernel, 0)
            total += kernel
        self.assertGreater(total, 0)
        perf = shutil.which("perf")
        if perf:
            if user is not None and kernel is not None:
                event = "instructions"
            elif user is not None:
                event = "instructions:u"
            else:
                event = "instructions:k"
            counted = self._perf_stat(perf, cmd, event)
            if counted is not None and counted > 0:
                self.assertLessEqual(total, counted * 5)
                self.assertLessEqual(counted, total * 5)


    def test_program_instructions_exclude_wrapper_prologue(self):
        assembler = shutil.which("as")
        linker = shutil.which("ld")
        if not assembler or not linker:
            self.skipTest("as/ld not available")
        source = (
            ".global _start\n"
            ".text\n"
            "_start:\n"
            "    xor %edi, %edi\n"
            "    push $60\n"
            "    pop %rax\n"
            "    syscall\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            asm_path = os.path.join(tmp, "tiny.s")
            obj_path = os.path.join(tmp, "tiny.o")
            exe_path = os.path.join(tmp, "tiny")
            with open(asm_path, "w", encoding="utf-8") as f:
                f.write(source)
            subprocess.run(
                [assembler, "-o", obj_path, asm_path],
                check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                timeout=30,
            )
            subprocess.run(
                [linker, "-o", exe_path, obj_path],
                check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                timeout=30,
            )
            proc = run_tm(["--format=json", "--", exe_path])
            self.assertEqual(proc.returncode, 0, proc.stderr)
            report = self.parse_json(proc)
            if report["instructions_user"] is None:
                self.skipTest("perf user instructions unavailable")
            self.assertGreater(report["instructions_user"], 0)
            self.assertLessEqual(report["instructions_user"], 10)
            if report["instructions_kernel"] is not None:
                self.assertGreater(report["instructions_kernel"], 0)

    def test_all_flag_all_formats(self):
        cmd = ["/bin/sh", "-c", "exit 0"]

        plain_json = self.parse_json(run_tm(["--format=json", "--", *cmd]))
        self.assertNotIn("cpu_all_ns", plain_json)
        self.assertNotIn("instructions_all", plain_json)
        self.assertNotIn("instructions_scope", plain_json)

        all_json = self.parse_json(run_tm(["--all", "--format=json", "--", *cmd]))
        user = all_json["instructions_user"]
        kernel = all_json["instructions_kernel"]
        self.assertIn("cpu_all_ns", all_json)
        self.assertIn("instructions_all", all_json)
        self.assertEqual(all_json["cpu_all_ns"], all_json["user_ns"] + all_json["sys_ns"])
        if user is not None and kernel is not None:
            self.assertEqual(all_json["instructions_all"], user + kernel)
        else:
            self.assertIsNone(all_json["instructions_all"])

        plain_csv = run_tm(["--format=csv", "--", *cmd])
        self.assertEqual(plain_csv.returncode, 0)
        plain_rows = list(csv.reader(io.StringIO(plain_csv.stderr.decode("utf-8"))))
        self.assertEqual(len(plain_rows), 2)
        self.assertEqual(len(plain_rows[0]), 32)
        self.assertEqual(len(plain_rows[1]), 32)
        self.assertNotIn("cpu_all_ns", plain_rows[0])
        self.assertNotIn("instructions_all", plain_rows[0])

        all_csv = run_tm(["--all", "--format=csv", "--", *cmd])
        self.assertEqual(all_csv.returncode, 0)
        all_rows = list(csv.reader(io.StringIO(all_csv.stderr.decode("utf-8"))))
        self.assertEqual(len(all_rows), 2)
        self.assertEqual(len(all_rows[0]), 34)
        self.assertEqual(len(all_rows[1]), 34)
        self.assertEqual(all_rows[0][6], "cpu_all_ns")
        self.assertEqual(all_rows[0][22], "instructions_all")
        self.assertEqual(
            all_rows[1][6],
            str(int(all_rows[1][4]) + int(all_rows[1][5])),
        )
        if all_rows[1][20] != "" and all_rows[1][21] != "":
            self.assertEqual(
                all_rows[1][22],
                str(int(all_rows[1][20]) + int(all_rows[1][21])),
            )
        else:
            self.assertEqual(all_rows[1][22], "")

        plain_text = run_tm(["--", *cmd]).stderr.decode("utf-8")
        self.assertNotIn("\n  all ", plain_text)
        self.assertNotIn("instructions all", plain_text)
        all_text = run_tm(["--all", "--", *cmd]).stderr.decode("utf-8")
        self.assertIn("\n  all ", all_text)
        if all_json["instructions_all"] is not None:
            self.assertIn("instructions all", all_text)
        else:
            self.assertNotIn("instructions all", all_text)

        plain_verbose = run_tm(["-v", "--", *cmd]).stderr.decode("utf-8")
        self.assertNotIn("CPU time (all)", plain_verbose)
        self.assertNotIn("Instructions (all)", plain_verbose)
        all_verbose = run_tm(["-v", "--all", "--", *cmd]).stderr.decode("utf-8")
        self.assertIn("CPU time (all) (seconds): ", all_verbose)
        if all_json["instructions_all"] is not None:
            self.assertIn("Instructions (all): ", all_verbose)
        else:
            self.assertNotIn("Instructions (all)", all_verbose)
        if user is not None:
            self.assertIn("Instructions (user): ", all_verbose)
        if kernel is not None:
            self.assertIn("Instructions (kernel): ", all_verbose)

    def _wait_tm_ready(self, pid, timeout=2.0):
        want = (
            (1 << (signal.SIGINT - 1))
            | (1 << (signal.SIGTERM - 1))
            | (1 << (signal.SIGCHLD - 1))
        )
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                with open(f"/proc/{pid}/status", "r", encoding="utf-8") as f:
                    for line in f:
                        if line.startswith("SigBlk:"):
                            mask = int(line.split()[1], 16)
                            if mask & want == want:
                                return True
                            break
            except OSError:
                return False
            time.sleep(0.001)
        return False

    def _check_runqueue(self, rq):
        if rq is not None:
            self.assertIsInstance(rq, dict)
            self.assertIs(rq["sampled"], True)
            self.assertIsInstance(rq["wait_ns"], int)
            self.assertGreaterEqual(rq["wait_ns"], 0)

    def test_runqueue_sleep_sampled(self):
        proc = run_tm(["--format=json", "--", "/bin/sleep", "0.05"])
        self.assertEqual(proc.returncode, 0)
        report = self.parse_json(proc)
        rq = report["runqueue"]
        self.assertIsInstance(rq, dict)
        self.assertIs(rq["sampled"], True)
        self.assertIsInstance(rq["wait_ns"], int)
        self.assertGreaterEqual(rq["wait_ns"], 0)

    def test_runqueue_true_no_fake_zero(self):
        proc = run_tm(["--format=json", "--", "/bin/true"])
        self.assertEqual(proc.returncode, 0)
        report = self.parse_json(proc)
        self._check_runqueue(report["runqueue"])

    def test_runqueue_churn_no_crash(self):
        script = "i=0; while [ $i -lt 30 ]; do true & i=$((i+1)); done; wait"
        proc = run_tm(["--format=json", "--", "sh", "-c", script], timeout=30)
        self.assertEqual(proc.returncode, 0)
        report = self.parse_json(proc)
        self._check_runqueue(report["runqueue"])


    def test_gpu_shape_and_csv_columns(self):
        proc = run_tm(["--format=json", "--", "/bin/sleep", "0.02"])
        self.assertEqual(proc.returncode, 0)
        report = self.parse_json(proc)
        gpu = report["gpu"]
        if gpu is not None:
            self.assertIs(gpu["sampled"], True)
            self.assertIsInstance(gpu["engine_busy_ns"], dict)
            for name, ns in gpu["engine_busy_ns"].items():
                self.assertIsInstance(name, str)
                self.assertIsInstance(ns, int)
                self.assertGreaterEqual(ns, 0)
        cproc = run_tm(["--format=csv", "--", "/bin/sleep", "0.02"])
        self.assertEqual(cproc.returncode, 0)
        rows = list(csv.reader(io.StringIO(cproc.stderr.decode("utf-8"))))
        self.assertEqual(len(rows), 2)
        self.assertEqual(len(rows[0]), 32)
        self.assertEqual(len(rows[1]), 32)
        row = rows[1]
        if any(cell != "" for cell in row[23:29]):
            self.assertEqual(row[29], "true")
        elif row[29] == "":
            self.assertEqual(row[23:29], [""] * 6)

    def test_gpu_live_drm_fdinfo(self):
        drm_path = "/dev/dri/renderD128"
        if not os.path.exists(drm_path):
            self.skipTest("no DRM render node")
        try:
            fd = os.open(drm_path, os.O_RDWR)
        except OSError as exc:
            self.skipTest(f"DRM render node not usable: {exc}")
        os.close(fd)
        code = (
            "import os, time\n"
            "fd = os.open('/dev/dri/renderD128', os.O_RDWR)\n"
            "time.sleep(0.12)\n"
            "os.close(fd)\n"
        )
        proc = run_tm(["--format=json", "--", sys.executable, "-c", code], timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        report = self.parse_json(proc)
        gpu = report["gpu"]
        self.assertIsNotNone(gpu, "expected GPU fdinfo counters for DRM-holding child")
        self.assertIs(gpu["sampled"], True)
        self.assertGreater(len(gpu["engine_busy_ns"]), 0)
        for name, ns in gpu["engine_busy_ns"].items():
            self.assertIsInstance(name, str)
            self.assertIsInstance(ns, int)
            self.assertGreaterEqual(ns, 0)

        cproc = run_tm(["--format=csv", "--", sys.executable, "-c", code], timeout=30)
        self.assertEqual(cproc.returncode, 0, cproc.stderr)
        rows = list(csv.reader(io.StringIO(cproc.stderr.decode("utf-8"))))
        self.assertEqual(len(rows), 2)
        self.assertEqual(len(rows[1]), 32)
        row = rows[1]
        self.assertEqual(row[29], "true")
        for cell in row[23:29]:
            self.assertTrue(cell == "" or cell.isdigit(), cell)
        self.assertTrue(
            any(cell != "" for cell in row[23:29]),
            "expected at least one GPU class total for DRM-holding child",
        )


    def test_energy_availability(self):
        cmd = ["/bin/sleep", "0.02"]
        jproc = run_tm(["--format=json", "--", *cmd], timeout=30)
        self.assertEqual(jproc.returncode, 0)
        raw = jproc.stderr.decode("utf-8")
        report = json.loads(raw)
        energy = report["energy"]
        if energy is None:
            self.assertIn('"energy":null', raw)
        else:
            self.assertEqual(set(energy.keys()), {"pkg_joules", "scope"})
            self.assertEqual(energy["scope"], "package")
            self.assertIsInstance(energy["pkg_joules"], (int, float))
            self.assertGreaterEqual(energy["pkg_joules"], 0)
            self.assertIsNotNone(
                re.search(
                    r'"energy":\{"pkg_joules":[0-9]+(?:\.[0-9]{1,6})?,"scope":"package"\}',
                    raw,
                ),
                raw,
            )

        cproc = run_tm(["--format=csv", "--", *cmd], timeout=30)
        self.assertEqual(cproc.returncode, 0)
        rows = list(csv.reader(io.StringIO(cproc.stderr.decode("utf-8"))))
        self.assertEqual(len(rows), 2)
        row = rows[1]
        self.assertEqual(len(row), 32)
        if row[31] == "":
            self.assertEqual(row[30], "")
        else:
            self.assertEqual(row[31], "package")
            self.assertRegex(row[30], r"^(0|[1-9][0-9]*)(\.[0-9]{1,6})?$")


    def test_sampler_cpu_budget(self):
        before = resource.getrusage(resource.RUSAGE_CHILDREN)
        proc = run_tm(["--format=json", "--", "/bin/sleep", "0.5"], timeout=5)
        after = resource.getrusage(resource.RUSAGE_CHILDREN)
        self.assertEqual(proc.returncode, 0)
        report = json.loads(proc.stderr.decode("utf-8"))
        cpu = (after.ru_utime - before.ru_utime) + (after.ru_stime - before.ru_stime)
        print(f"\nsampler cpu tm sleep 0.5: {cpu:.4f}s real_ns={report['real_ns']}")
        self.assertLess(cpu, 0.2)
        self.assertLess(report["real_ns"], 750_000_000)


    def test_bad_flags_and_missing_command(self):
        for args in (["--bogus", "true"], ["--format=xml", "true"], [], ["--"]):
            proc = run_tm(args)
            self.assertNotEqual(proc.returncode, 0, args)
            self.assertEqual(proc.stdout, b"", args)
            err = proc.stderr.decode("utf-8")
            self.assertIn("usage: tm", err, args)
            self.assertNotIn("{", err, args)
            self.assertNotIn("\tCommand being timed", err, args)


    def _parse_time_rows(self, text):
        rows = []
        for line in text.splitlines():
            if line.startswith("\t") and ": " in line:
                label, value = line[1:].split(": ", 1)
                rows.append((label, value))
        return rows

    def _parse_elapsed_seconds(self, value):
        parts = value.split(":")
        if len(parts) == 2:
            return int(parts[0]) * 60 + float(parts[1])
        return int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])

    @unittest.skipUnless(os.path.exists("/usr/bin/time"), "/usr/bin/time missing")
    def test_verbose_differential(self):
        workloads = [
            ["/bin/sleep", "0.2"],
            [sys.executable, "-c", "exec('x=0\\nfor i in range(2500000): x+=i')"],
            [
                sys.executable,
                "-c",
                "exec('import time\\nb=bytearray(32*1024*1024)\\nend=time.monotonic()+0.15\\ni=0\\nwhile time.monotonic()<end:\\n b[(i*4096)%len(b)]=(i&255)\\n i+=1')",
            ],
            ["/bin/sh", "-c", "sleep 0.05 & sleep 0.15"],
        ]
        average_labels = [
            "Average shared text size (kbytes)",
            "Average unshared data size (kbytes)",
            "Average stack size (kbytes)",
            "Average total size (kbytes)",
            "Average resident set size (kbytes)",
        ]
        simple_int_labels = [
            "Major (requiring I/O) page faults",
            "Minor (reclaiming a frame) page faults",
            "Voluntary context switches",
            "Involuntary context switches",
            "Swaps",
            "File system inputs",
            "File system outputs",
            "Socket messages sent",
            "Socket messages received",
            "Signals delivered",
        ]
        env = {**os.environ, "LC_ALL": "C"}
        for cmd in workloads:
            with self.subTest(cmd=cmd):
                tm_runs = []
                gnu_runs = []
                for _ in range(3):
                    tm_proc = run_tm(["-v", "--", *cmd], timeout=30)
                    gnu_proc = subprocess.run(
                        ["/usr/bin/time", "-v", "--", *cmd],
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        timeout=30,
                        env=env,
                    )
                    self.assertEqual(tm_proc.returncode, 0)
                    self.assertEqual(gnu_proc.returncode, 0)
                    tm_runs.append(
                        self._parse_time_rows(tm_proc.stderr.decode("utf-8", "replace"))
                    )
                    gnu_runs.append(
                        self._parse_time_rows(gnu_proc.stderr.decode("utf-8", "replace"))
                    )
                gnu_labels = [label for label, _ in gnu_runs[0]]
                for tm_rows, gnu_rows in zip(tm_runs, gnu_runs):
                    self.assertGreaterEqual(len(tm_rows), len(gnu_rows))
                    self.assertEqual(
                        [label for label, _ in tm_rows[: len(gnu_rows)]], gnu_labels
                    )
                tm_maps = [dict(rows) for rows in tm_runs]
                gnu_maps = [dict(rows) for rows in gnu_runs]
                tm_map = tm_maps[0]
                gnu_map = gnu_maps[0]
                self.assertEqual(tm_map["Command being timed"], gnu_map["Command being timed"])
                for label in average_labels:
                    for m in tm_maps + gnu_maps:
                        self.assertEqual(m[label], "0", label)
                for label in ("User time (seconds)", "System time (seconds)"):
                    tm_v = min(float(m[label]) for m in tm_maps)
                    gnu_v = min(float(m[label]) for m in gnu_maps)
                    self.assertLessEqual(abs(tm_v - gnu_v), 0.03 + 1e-9, (label, tm_v, gnu_v))
                tm_cpu = statistics.median(
                    int(m["Percent of CPU this job got"].rstrip("%")) for m in tm_maps
                )
                gnu_cpu = statistics.median(
                    int(m["Percent of CPU this job got"].rstrip("%")) for m in gnu_maps
                )
                self.assertLessEqual(abs(tm_cpu - gnu_cpu), 2, (tm_cpu, gnu_cpu))
                tm_elapsed = min(
                    self._parse_elapsed_seconds(
                        m["Elapsed (wall clock) time (h:mm:ss or m:ss)"]
                    )
                    for m in tm_maps
                )
                gnu_elapsed = min(
                    self._parse_elapsed_seconds(
                        m["Elapsed (wall clock) time (h:mm:ss or m:ss)"]
                    )
                    for m in gnu_maps
                )
                self.assertLessEqual(abs(tm_elapsed - gnu_elapsed), 0.05 + 1e-9)
                for m in tm_maps + gnu_maps:
                    rss = int(m["Maximum resident set size (kbytes)"])
                    self.assertGreater(rss, 0)
                    self.assertLess(rss, 10_000_000)
                    if "bytearray" in " ".join(cmd):
                        self.assertGreater(rss, 20_000)
                    for label in simple_int_labels:
                        self.assertGreaterEqual(int(m[label]), 0, label)
                page = str(os.sysconf("SC_PAGE_SIZE"))
                for m in tm_maps + gnu_maps:
                    self.assertEqual(m["Page size (bytes)"], page)
                    self.assertEqual(m["Exit status"], "0")

        jp = run_tm(["--format=json", "--", "/bin/true"])
        self.assertEqual(jp.returncode, 0)
        report = json.loads(jp.stderr.decode("utf-8"))
        for key in report:
            self.assertNotIn("avg", key.lower())
            self.assertNotIn("average", key.lower())
        cp = run_tm(["--format=csv", "--", "/bin/true"])
        self.assertEqual(cp.returncode, 0)
        rows = list(csv.reader(io.StringIO(cp.stderr.decode("utf-8"))))
        self.assertEqual(len(rows), 2)
        for cell in rows[0]:
            self.assertNotIn("avg", cell.lower())
            self.assertNotIn("average", cell.lower())

    def test_json_csv_contract(self):
        expected_keys = {
            "command", "exit_status", "signal", "real_ns", "user_ns", "sys_ns",
            "cpu_percent", "maxrss_kb", "minor_faults", "major_faults",
            "voluntary_switches", "involuntary_switches", "swaps",
            "fs_in_blocks", "fs_out_blocks", "msgs_sent", "msgs_received",
            "signals", "page_size", "instructions_user", "instructions_kernel",
            "runqueue", "gpu", "energy",
        }
        expected_header = (
            "command,exit_status,signal,real_ns,user_ns,sys_ns,cpu_percent,"
            "maxrss_kb,minor_faults,major_faults,voluntary_switches,"
            "involuntary_switches,swaps,fs_in_blocks,fs_out_blocks,msgs_sent,"
            "msgs_received,signals,page_size,instructions_user,instructions_kernel,"
            "runqueue_wait_ns,runqueue_sampled,gpu_engine_render_ns,"
            "gpu_engine_copy_ns,gpu_engine_video_ns,gpu_engine_video_enhance_ns,"
            "gpu_engine_compute_ns,gpu_engine_other_ns,gpu_sampled,"
            "energy_pkg_joules,energy_scope"
        )
        args = [
            "/bin/sh", "-c", "exit 0", "sh",
            "a,b", 'c"d', "it's", "line\nbreak", "",
        ]
        jp = run_tm(["--format=json", "--", *args], timeout=30)
        self.assertEqual(jp.returncode, 0)
        self.assertEqual(jp.stdout, b"")
        tool = subprocess.run(
            [sys.executable, "-m", "json.tool"],
            input=jp.stderr,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        self.assertEqual(tool.returncode, 0, tool.stderr)
        report = json.loads(jp.stderr.decode("utf-8"))
        self.assertEqual(set(report.keys()), expected_keys)
        self.assertEqual(report["command"], args)
        self.assertEqual(report["exit_status"], 0)
        self.assertIsNone(report["signal"])
        self.assertEqual(report["page_size"], os.sysconf("SC_PAGE_SIZE"))
        self.assertIsInstance(report["cpu_percent"], (int, float))
        self.assertNotIn("instructions_scope", report)
        for key in ("instructions_user", "instructions_kernel"):
            if report[key] is not None:
                self.assertIsInstance(report[key], int)
                self.assertGreater(report[key], 0)
        rq = report["runqueue"]
        if rq is not None:
            self.assertEqual(set(rq.keys()), {"wait_ns", "sampled"})
            self.assertIs(rq["sampled"], True)
            self.assertIsInstance(rq["wait_ns"], int)
            self.assertGreaterEqual(rq["wait_ns"], 0)
        gpu = report["gpu"]
        if gpu is not None:
            self.assertEqual(set(gpu.keys()), {"engine_busy_ns", "sampled"})
            self.assertIs(gpu["sampled"], True)
            self.assertIsInstance(gpu["engine_busy_ns"], dict)
            for name, ns in gpu["engine_busy_ns"].items():
                self.assertIsInstance(name, str)
                self.assertIsInstance(ns, int)
                self.assertGreaterEqual(ns, 0)
        energy = report["energy"]
        if energy is not None:
            self.assertEqual(set(energy.keys()), {"pkg_joules", "scope"})
            self.assertEqual(energy["scope"], "package")
            self.assertIsInstance(energy["pkg_joules"], (int, float))
            self.assertGreaterEqual(energy["pkg_joules"], 0)

        cp = run_tm(["--format=csv", "--", *args], timeout=30)
        self.assertEqual(cp.returncode, 0)
        rows = list(csv.reader(io.StringIO(cp.stderr.decode("utf-8"))))
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0], expected_header.split(","))
        self.assertEqual(len(rows[1]), 32)
        row = rows[1]
        self.assertEqual(shlex.split(row[0]), args)
        self.assertEqual(row[1], "0")
        self.assertEqual(row[2], "")
        self.assertTrue(row[19] == "" or row[19].isdigit(), row[19])
        self.assertTrue(row[20] == "" or row[20].isdigit(), row[20])
        self.assertEqual(row[21] == "", row[22] == "")
        if row[21] != "":
            self.assertTrue(row[21].isdigit(), row[21])
            self.assertEqual(row[22], "true")
        self.assertIn(row[29], ("", "true"))
        if row[29] == "":
            self.assertEqual(row[23:29], [""] * 6)
        else:
            for cell in row[23:29]:
                self.assertTrue(cell == "" or cell.isdigit(), cell)
        self.assertEqual(row[30] == "", row[31] == "")
        if row[30] != "":
            self.assertEqual(row[31], "package")
            self.assertRegex(row[30], r"^(0|[1-9][0-9]*)(\.[0-9]{1,6})?$")

    def test_interrupt_sigint_and_sigterm_forward(self):
        for sig, want_rc, want_sig in (
            (signal.SIGINT, 130, 2),
            (signal.SIGTERM, 143, 15),
        ):
            with self.subTest(sig=sig):
                p = subprocess.Popen(
                    [BIN, "--format=json", "--", "/bin/sleep", "5"],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )
                self.assertTrue(self._wait_tm_ready(p.pid), "tm did not block signals")
                p.send_signal(sig)
                out, err = p.communicate(timeout=5)
                self.assertEqual(p.returncode, want_rc)
                self.assertEqual(out, b"")
                report = json.loads(err.decode("utf-8"))
                self.assertEqual(report["exit_status"], want_rc)
                self.assertEqual(report["signal"], want_sig)

    def test_interrupt_child_traps_sigint_exits_7(self):
        with tempfile.TemporaryDirectory() as d:
            ready = os.path.join(d, "ready")
            cmd = [
                "/bin/sh", "-c",
                f'trap "exit 7" INT; : > {shlex.quote(ready)}; while :; do sleep 0.05; done',
            ]
            p = subprocess.Popen(
                [BIN, "--format=json", "--", *cmd],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and not os.path.exists(ready):
                if p.poll() is not None:
                    break
                time.sleep(0.005)
            self.assertTrue(os.path.exists(ready), "child did not install SIGINT trap")
            p.send_signal(signal.SIGINT)
            out, err = p.communicate(timeout=5)
        self.assertEqual(p.returncode, 7)
        self.assertEqual(out, b"")
        report = json.loads(err.decode("utf-8"))
        self.assertEqual(report["exit_status"], 7)
        self.assertIsNone(report["signal"])

    def test_interrupt_signal_storm(self):
        p = subprocess.Popen(
            [BIN, "--format=json", "--", "/bin/sleep", "5"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        self.assertTrue(self._wait_tm_ready(p.pid), "tm did not block signals")
        for i in range(20):
            p.send_signal(signal.SIGINT if i % 2 == 0 else signal.SIGTERM)
            time.sleep(0.001)
        out, err = p.communicate(timeout=5)
        self.assertIn(p.returncode, (130, 143))
        self.assertEqual(out, b"")
        report = json.loads(err.decode("utf-8"))
        self.assertEqual(report["exit_status"], p.returncode)
        if p.returncode == 130:
            self.assertEqual(report["signal"], 2)
        else:
            self.assertEqual(report["signal"], 15)

    def test_interrupt_group_sigint_race(self):
        with tempfile.TemporaryDirectory() as d:
            for trial in range(3):
                sentinel = os.path.join(d, f"sentinel-{trial}")
                script = f"echo ran > {sentinel}"
                p = subprocess.Popen(
                    [BIN, "--format=json", "--", "/bin/sh", "-c", script],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    start_new_session=True,
                )
                deadline = time.monotonic() + 1.0
                while time.monotonic() < deadline and p.poll() is None:
                    try:
                        with open(f"/proc/{p.pid}/status", "r", encoding="utf-8") as f:
                            for line in f:
                                if line.startswith("SigBlk:"):
                                    mask = int(line.split()[1], 16)
                                    if mask & (1 << (signal.SIGINT - 1)):
                                        deadline = 0
                                    break
                    except OSError:
                        break
                    time.sleep(0.0005)
                if p.poll() is None:
                    for _ in range(12):
                        try:
                            os.killpg(p.pid, signal.SIGINT)
                        except ProcessLookupError:
                            break
                        time.sleep(0.0005)
                out, err = p.communicate(timeout=5)
                rc = p.returncode
                ran = os.path.exists(sentinel)
                if not ran:
                    self.assertNotEqual(rc, 0, "fake normal exit 0 without sentinel")
                    if rc == -signal.SIGINT:
                        continue
                    self.assertEqual(
                        rc, 130,
                        f"expected signal 2 termination or exit 130; got {rc}, stderr={err[:200]!r}",
                    )
                    report = json.loads(err.decode("utf-8"))
                    self.assertEqual(report["exit_status"], 130)
                    self.assertEqual(report["signal"], 2)

    def test_background_grandchild_does_not_hang(self):
        # Direct child is sh; the background sleep is reparented when sh exits and is
        # intentionally outside tm's ppid-walk scope (documented loss, no subreaper).
        # Use a file for stderr so pipe EOF does not wait on the surviving grandchild.
        with tempfile.TemporaryFile() as errf:
            start = time.monotonic()
            p = subprocess.Popen(
                [BIN, "--format=json", "--", "/bin/sh", "-c", "sleep 2 &"],
                stdout=subprocess.DEVNULL,
                stderr=errf,
            )
            p.wait(timeout=3)
            elapsed = time.monotonic() - start
            self.assertEqual(p.returncode, 0)
            errf.seek(0)
            raw = errf.read()
        self.assertLess(elapsed, 1.0)
        report = json.loads(raw.decode("utf-8"))
        self.assertEqual(report["exit_status"], 0)
        self.assertIsNone(report["signal"])

    def test_overhead_and_short_commands(self):
        reals = []
        overheads = []
        reports = []
        for _ in range(10):
            t0 = time.monotonic()
            proc = run_tm(["--format=json", "--", "/bin/true"], timeout=30)
            t1 = time.monotonic()
            self.assertEqual(proc.returncode, 0)
            report = json.loads(proc.stderr.decode("utf-8"))
            reports.append(report)
            reals.append(report["real_ns"])
            overheads.append(int((t1 - t0) * 1e9) - report["real_ns"])
        med_real = statistics.median(reals)
        med_over = statistics.median(overheads)
        print(
            f"\noverhead /bin/true: median real_ns={med_real} "
            f"median wall-minus-real_ns={med_over}"
        )
        self.assertLess(med_real, 10_000_000)
        self.assertLess(med_over, 25_000_000)
        for report in reports:
            self._check_runqueue(report["runqueue"])
            gpu = report["gpu"]
            if gpu is not None:
                self.assertIs(gpu["sampled"], True)
                self.assertIsInstance(gpu["engine_busy_ns"], dict)
            energy = report["energy"]
            if energy is not None:
                self.assertEqual(set(energy.keys()), {"pkg_joules", "scope"})
                self.assertEqual(energy["scope"], "package")

        fennel = shutil.which("fennel")
        if fennel:
            f_reals = []
            f_over = []
            for _ in range(10):
                t0 = time.monotonic()
                proc = run_tm(["--format=json", "--", fennel, "-v"], timeout=30)
                t1 = time.monotonic()
                self.assertEqual(proc.returncode, 0)
                report = json.loads(proc.stderr.decode("utf-8"))
                f_reals.append(report["real_ns"])
                f_over.append(int((t1 - t0) * 1e9) - report["real_ns"])
            med_f_real = statistics.median(f_reals)
            med_f_over = statistics.median(f_over)
            print(
                f"overhead fennel -v: median real_ns={med_f_real} "
                f"median wall-minus-real_ns={med_f_over}"
            )
            self.assertLess(med_f_real, 300_000_000)
            self.assertLess(med_f_over, 25_000_000)

    def test_default_text_separation_and_per_line_format(self):
        header = "\n─── tm ────────────────────────────────────────────\n"
        proc = run_tm(
            [
                "--",
                "/bin/sh",
                "-c",
                "printf 'prog-stderr-no-newline' >&2; printf 'prog-stdout\\n'",
            ]
        )
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout, b"prog-stdout\n")
        err = proc.stderr.decode("utf-8")
        self.assertIn("prog-stderr-no-newline" + header, err)
        lines = err.split(header, 1)[1].splitlines()
        self.assertGreaterEqual(len(lines), 4)
        self.assertEqual(
            [line[2:16].rstrip() for line in lines[:4]],
            ["real", "user", "sys", "maxrss"],
        )
        self.assertTrue(all(line.startswith("  ") for line in lines), lines)
        numeric_ends = set()
        for line in lines:
            m = re.match(r"^  (?P<label>.+?)\s+(?P<num>[0-9][0-9.,]*)(?: .*)?$", line)
            self.assertIsNotNone(m, line)
            numeric_ends.add(m.end("num"))
        self.assertEqual(len(numeric_ends), 1, lines)
        self.assertFalse(any("real" in line and "user" in line for line in lines), lines)
        self.assertFalse(
            any(word in err for word in ("nanos", "micros", "millis", "secs")),
            err,
        )

        heavy = [sys.executable, "-c", "exec('x=0\\nfor i in range(2000000): x+=i')"]
        js = self.parse_json(run_tm(["--format=json", "--", *heavy]))
        counts = [
            v for v in (js["instructions_user"], js["instructions_kernel"])
            if v is not None
        ]
        if any(v > 999 for v in counts):
            heavy_err = run_tm(["--", *heavy]).stderr.decode("utf-8")
            self.assertIn(header, heavy_err)
            ins_lines = [
                line
                for line in heavy_err.split(header, 1)[1].splitlines()
                if line.startswith("  instructions ")
            ]
            self.assertGreaterEqual(len(ins_lines), 1, ins_lines)
            for line in ins_lines:
                self.assertRegex(
                    line,
                    r"^  instructions (user|kernel) +[0-9]{1,3}(,[0-9]{3})*$",
                )

    def test_json_csv_unchanged_by_text_framing(self):
        cmd = ["--", "/bin/true"]
        proc_json = run_tm(["--format=json", *cmd])
        self.assertEqual(proc_json.returncode, 0)
        self.assertTrue(proc_json.stderr.startswith(b"{"))
        self.assertNotIn("─── tm ───".encode(), proc_json.stderr)
        self.parse_json(proc_json)

        proc_csv = run_tm(["--format=csv", *cmd])
        self.assertEqual(proc_csv.returncode, 0)
        self.assertTrue(proc_csv.stderr.startswith(b"command,"))
        self.assertNotIn("─── tm ───".encode(), proc_csv.stderr)


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("usage: acceptance.py BINARY", file=sys.stderr)
        sys.exit(2)
    if not os.path.isfile(BIN):
        print(MISSING_BIN, file=sys.stderr)
        sys.exit(1)
    unittest.main(argv=[sys.argv[0]], verbosity=2)
