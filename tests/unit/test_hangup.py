"""A command that changes things goes on when its terminal goes away (SIGHUP): its output to its log only,
and the command it runs then (qm, ssh, ...) goes on too."""

import os
import subprocess
import sys

CHILD = """
import os, signal, subprocess, sys, time
from pvelab import cli, ui
ui.use_log(sys.argv[1])
os.isatty = lambda fd: True             # as on a terminal
cli.keep_going_on_hangup()
print("before", flush=True)
child = subprocess.Popen([sys.executable, "-c", "import sys, time; time.sleep(1); open(sys.argv[1], 'a').write('child-done ')", sys.argv[1]])
os.killpg(0, signal.SIGHUP)              # as bash does to the whole job when the ssh session goes
time.sleep(0.5)                          # the waiting thread detaches
print("after", flush=True)
ui.log("still running, child exit %d" % child.wait())
"""


def test_hangup_goes_on_with_output_to_the_log(tmp_path):
    logf = tmp_path / "cmd.log"
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)}
    r = subprocess.run([sys.executable, "-c", CHILD, str(logf)], env=env, capture_output=True, text=True,
                       timeout=60, start_new_session=True)       # its own process group, to send SIGHUP to
    assert r.returncode == 0, r.stderr
    assert r.stdout == "before\n"                        # after the hangup: nothing more to the terminal
    text = logf.read_text()
    assert "terminal closed (hangup)" in text            # it went on to the end
    assert "child-done" in text and "child exit 0" in text   # and so did the command running at the hangup
