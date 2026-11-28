"""Entry point: argument dispatch, root / PVE checks, the lock."""

import fcntl
import shlex
import os
import shutil
import signal
import threading
import subprocess
import sys
import time
from functools import partial

from .commands.adopt import cmd_adopt
from .commands.forward import cmd_forward
from .commands.reach import cmd_reach
from .commands.owner import cmd_owner
from . import migrate
from .commands.access import cmd_block, cmd_expose, cmd_isolate
from .commands.complete import cmd_complete, cmd_completion
from .commands.create import cmd_create
from .commands.destroy import cmd_destroy
from .commands.handout import cmd_handout
from .commands.listing import cmd_list
from .commands.move import cmd_move
from .commands.passwd import cmd_passwd
from .commands.rename import cmd_rename
from .commands.netcmd import (cmd_net, cmd_net_check, cmd_net_create, cmd_net_fix, cmd_net_pool, cmd_net_remove,
                              cmd_net_rename, cmd_net_set, cmd_net_token)
from .commands.node import cmd_node_add, cmd_node_list, cmd_node_remove, cmd_node_rename, cmd_node_upgrade
from .commands.power import cmd_power
from .commands.resize import cmd_resize
from .commands.run import cmd_run
from .commands.scripts import cmd_scripts
from .commands.snapshots import cmd_rollback, cmd_snapshot
from .commands.ssh import cmd_ssh
from .commands.status import cmd_status
from .commands.templates import cmd_delete_template, cmd_pull, cmd_save_template, cmd_templates
from .commands.top import cmd_top
from .commands.zonecmd import cmd_zone, cmd_zone_remove, cmd_zone_set
from .commands.upgrade import cmd_upgrade, cmd_version, copies_warnings
from .config import CRED, LAB_DIR, LOG_DIR
from .helptext import USAGE, UsageError, bad_usage, command_help
from . import VERSION
from .util import did_you_mean, LabError, die, elevate, warn
from .templates import ensure_snippet
from .ui import interactive, log, start_log
from . import renaming
from .wizard import wizard


# The commands: name -> (function(args), locking). "none" needs no root and no PVE (handled first);
# "read" only looks and runs while another pvelab works; "write" takes the lock and logs to
# LOG_DIR/<name>-<time>.log; "dry" is "write" that also takes --dry-run (then the function gets dry=True,
# only looks, and runs without the lock). A name of two words ("node add") is that subcommand: the
# longest match counts (see command()).
COMMANDS = {
    "create": (cmd_create, "write"),
    "list": (cmd_list, "read"),
    "ls": (cmd_list, "read"),
    "start": (partial(cmd_power, "start"), "write"),
    "stop": (partial(cmd_power, "stop"), "write"),
    "reboot": (partial(cmd_power, "reboot"), "write"),
    "destroy": (cmd_destroy, "dry"),
    "resize": (cmd_resize, "dry"),
    "ssh": (cmd_ssh, "read"),
    "rollback": (cmd_rollback, "dry"),
    "passwd": (cmd_passwd, "dry"),           # an owner's password; --check: did users change theirs
    "rename": (cmd_rename, "dry"),           # one VM's new name (and hostname)
    "snapshot": (cmd_snapshot, "write"),
    "run": (cmd_run, "write"),
    "expose": (cmd_expose, "write"),
    "isolate": (cmd_isolate, "write"),
    "block": (cmd_block, "write"),
    "unblock": (partial(cmd_block, on=False), "write"),
    "top": (cmd_top, "read"),
    "status": (cmd_status, "read"),
    "handout": (cmd_handout, "read"),
    "templates": (cmd_templates, "read"),
    "pull": (cmd_pull, "write"),
    "save-template": (cmd_save_template, "write"),
    "delete-template": (cmd_delete_template, "write"),
    "node": (cmd_node_list, "read"),         # node, node list: the hosts (anything else: its usage)
    "node add": (cmd_node_add, "write"),
    "node rename": (cmd_node_rename, "dry"), # alone: finishes an unfinished rename
    "node upgrade": (cmd_node_upgrade, "dry"),
    "node remove": (cmd_node_remove, "dry"),  # a host that is gone for good
    "move": (cmd_move, "dry"),
    "net": (cmd_net, "read"),               # net, net list: the networks
    "net create": (cmd_net_create, "write"),
    "net check": (cmd_net_check, "read"),   # does a VM on that bridge get a network? (a namespace tries it)
    "net fix": (cmd_net_fix, "write"),      # a net's own rules again in order (one was missing)
    "net set": (cmd_net_set, "dry"),        # a network's range or gateway, with its VMs
    "net rename": (cmd_net_rename, "dry"),  # --rename-vms: its VMs' names follow
    "net remove": (cmd_net_remove, "dry"),
    "net pool": (cmd_net_pool, "dry"),      # PVE pool pvelab-NAME: the net's VMs, and every VM made there later
    "net token": (cmd_net_token, "dry"),    # an API token that may only read the pool's VMs (VM.Audit)
    "zone": (cmd_zone, "read"),             # zone, zone list: PVE's SDN zones, their hosts, peers and nets
    "zone set": (cmd_zone_set, "dry"),      # a VXLAN zone's hosts (--nodes) or its peers (--peers auto)
    "zone remove": (cmd_zone_remove, "dry"),  # a zone without vnets
    "owner": (cmd_owner, "write"),           # owner VM... KEY: whose VMs these are
    "adopt": (cmd_adopt, "dry"),             # a VM made by hand on a pvelab net becomes pvelab's
    "forward": (cmd_forward, "dry"),         # ports (TCP, UDP) or ping of this host to one VM
    "reach": (cmd_reach, "dry"),             # one VM reaches the VMs of every other net of its zone
    "migrate": (migrate.cmd_migrate, "dry"),  # VMs made before: their facts into the registry (asks first)
    "upgrade": (lambda args: cmd_upgrade(), "none"),
    "scripts": (cmd_scripts, "none"),        # read-only, from the library
}
ALIASES = {"nodes": "node", "nets": "net", "zones": "zone"}
DRY_RUN = [c for c, (_, locking) in COMMANDS.items() if locking == "dry"]
NO_ROOT = ("version", "completion", "help")
NAMES = [*dict.fromkeys(c.split()[0] for c in COMMANDS), *ALIASES, *NO_ROOT]    # what may come first


def command(cmd, args):
    """The COMMANDS name that cmd and args run: 'node add' before 'node' (aliases resolved)."""
    cmd = ALIASES.get(cmd, cmd)
    return f"{cmd} {args[0]}" if args and f"{cmd} {args[0]}" in COMMANDS else cmd


SBIN = ("/usr/local/sbin", "/usr/sbin", "/sbin")    # qm, ifup, iptables, ... (not in every user's / sudo's PATH)


def main(argv=None):
    sys.stdout.reconfigure(line_buffering=True)      # keep order with qm output under tee
    path = os.environ.get("PATH", "").split(os.pathsep)
    os.environ["PATH"] = os.pathsep.join(path + [d for d in SBIN if d not in path])
    args = list(sys.argv[1:] if argv is None else argv)
    cmd = args.pop(0) if args else ""
    if cmd == "__complete":                     # bash tab completion: quick, never asks anything
        return cmd_complete(args)
    if cmd == "completion":
        return cmd_completion()
    if cmd in ("version", "--version", "-V"):
        return cmd_version()
    if cmd in ("help", "-h", "--help"):
        print((args and command_help(args[0])) or USAGE)
        return
    menu = not cmd and interactive()
    if cmd not in NAMES and not menu:
        sys.exit(USAGE if not cmd else f"pvelab: unknown command '{cmd}'"
                 + did_you_mean(cmd, NAMES) + f"\n\n{USAGE}")
    if "-h" in args or "--help" in args:
        print(command_help(cmd))
        return
    name = command(cmd, args)
    run_cmd, locking = COMMANDS.get(name, (None, "write"))
    if locking == "none":
        return run_cmd(args)
    dry = "--dry-run" in args
    if dry and locking != "dry":
        bad_usage(f"--dry-run works with {', '.join(DRY_RUN)}")
    if dry:
        args = [a for a in args if a != "--dry-run"]
        run_cmd = partial(run_cmd, dry=True)
    pve_check()                                  # before sudo: no point asking on another machine
    if os.geteuid() != 0:
        elevate()
    cfs_check()                                  # as root: an unfinished rename (in LAB_DIR) can explain it
    if sys.stderr.isatty() and not VERSION.startswith("dev") and not os.environ.get("PVELAB_WIZARD_STEP"):
        for line in copies_warnings():
            warn(line)
    os.umask(0o077)
    os.makedirs(LAB_DIR, exist_ok=True)
    os.chmod(LAB_DIR, 0o700)
    if os.path.exists(CRED):                     # VMs not migrated yet read it; pvelab writes it no more
        os.chmod(CRED, 0o600)
    lock = None
    renaming_now = name == "node rename"     # it finishes one itself
    if not dry and not renaming_now and renaming.pending():
        lock = take_lock()                       # a reboot stopped `node rename`: finish it first
        try:
            renaming.resume(auto=True)
        except LabError as e:
            if locking != "read":
                raise
            warn(str(e))
    if menu:                                     # each command it runs is a pvelab of its own, which locks
        if lock:
            lock.close()
        return wizard()
    if locking != "read":
        migrate_hint(name)                       # VMs made before: one line, pvelab migrate moves them
    if locking == "read" or dry:                 # only looks: fine while another pvelab works
        return run_cmd(args)
    lock = lock or take_lock()
    start_log(LOG_DIR, name.replace(" ", "-"))
    keep_going_on_hangup()                       # an ssh session that drops does not stop it half-way
    ensure_snippet()                             # hand clones of a template get the current vendor-data
    run_cmd(args)


def keep_going_on_hangup():
    """A command that changes things goes on to its end when its terminal goes away (an ssh session dropped
    or closed: SIGHUP), as a half-done create or run would leave VMs half set up. SIGHUP is blocked, not
    caught: the commands pvelab runs (qm, ssh, ...) inherit the blocked signal, so the hangup that bash sends
    to the whole job does not stop the one running then either (dash resets the mask: sh -c does not keep it). A thread waits for it and detaches. Called
    before any other thread starts (they inherit the mask), on a terminal only."""
    if not any(os.isatty(fd) for fd in (0, 1, 2)):    # no terminal (cron, a pipe, tests): none to go away
        return
    signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGHUP})
    threading.Thread(target=lambda: (signal.sigwait({signal.SIGHUP}), detach()), daemon=True).start()


def detach():
    """After the hangup: the output goes to the log only, and a question gets no answer (EOFError) instead
    of waiting for a terminal that is gone."""
    null = os.open(os.devnull, os.O_RDWR)
    for fd in (0, 1, 2):
        os.dup2(null, fd)
    os.close(null)
    log("terminal closed (hangup): going on to the end; the output is in this log only")


NO_MIGRATE = {"node add", "node rename", "node upgrade", "node remove", "pull", "save-template",
              "delete-template", "migrate"}   # hosts and templates, not VMs (or migrate itself): no hint


def migrate_hint(name):
    """migrate.hint before a command that works on VMs (it is quiet when the VMs cannot be read)."""
    if name not in NO_MIGRATE:
        migrate.hint()


def take_lock():
    """The lock file, locked (kept open while this pvelab runs); stop if another pvelab has it, saying
    which one (its pid, command and start time are written in the file)."""
    lock = open(f"{LAB_DIR}/.lock", "a+")         # not "w": that would wipe the holder's line before the check
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lock.seek(0)
        die(lock_message(lock.read()))
    lock.seek(0)
    lock.truncate()
    lock.write(f"{os.getpid()} {time.strftime('%Y-%m-%d %H:%M:%S')} pvelab {shlex.join(sys.argv[1:])}\n")
    lock.flush()
    return lock


def lock_message(holder):
    """Why this pvelab stops: the one that holds the lock (holder: its line in the lock file), and how to
    end it when it hangs."""
    parts = holder.strip().split(" ", 3)
    if len(parts) < 4 or not parts[0].isdigit():
        return ("another pvelab is running (a create, run, ... not finished yet) - try again when it is done\n"
                f"  which one: sudo fuser -v {LAB_DIR}/.lock")
    pid, day, at, cmd = parts
    return (f"another pvelab is running: {cmd} (pid {pid}, since {day} {at}) - try again when it is done.\n"
            f"  where: ps -o pid,tty,etime,args -p {pid}   (another terminal or ssh session?)\n"
            f"  if it hangs: kill {pid}   (Ctrl-C there does the same)")


def pve_check():
    """Stop with what is missing unless this is a working PVE node (all of it readable without root)."""
    if not shutil.which("qm"):
        die("not a Proxmox VE host: there is no 'qm' command (package qemu-server)")


def cfs_check():
    """Stop unless /etc/pve is usable here; during an unfinished rename of this host, say why and what to do."""
    if not os.path.isdir("/etc/pve/local"):       # pmxcfs not mounted, or no node dir for this hostname
        if renaming.pending() and renaming.load().get("local"):
            die(renaming.stuck())
        host = os.uname().nodename
        die(f"/etc/pve is not usable for node '{host}' (pve-cluster not running?).\n"
            f"  check: systemctl status pve-cluster; getent hosts {host}\n"
            f"  the hostname must resolve to this host's IP in /etc/hosts; after renaming a node,\n"
            f"  its VMs stay under /etc/pve/nodes/<old name>/")


def entry():
    """Console entry point: main() with errors as one line instead of a traceback."""
    try:
        main()
    except UsageError as e:                  # what is wrong, then that command's help
        cmd = sys.argv[1] if len(sys.argv) > 1 else ""
        sys.exit(f"pvelab: {e}\n\n{command_help(cmd) or ''}".rstrip())
    except BrokenPipeError:                  # output piped into head & co. (before OSError: a subclass)
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        sys.exit(141)
    except FileNotFoundError as e:           # a command (or file) that isn't there (before OSError)
        sys.exit(f"pvelab: not found: {e.filename} (is its package installed?)")
    except (LabError, OSError, subprocess.CalledProcessError) as e:
        log(f"ERROR: {e}")                   # the command's log says why it stopped, too
        sys.exit(f"pvelab: {e}")
    except KeyboardInterrupt:
        log("ERROR: interrupted (Ctrl-C)")
        sys.exit(130)
    except EOFError:                         # a question with its input closed (piped, < /dev/null)
        log("ERROR: a question got no answer (input closed)")
        sys.exit("\npvelab: a question got no answer (input closed): stopped there")
