"""One SSH connection, many channels.

The whole app hangs off a single authenticated paramiko Transport:
  - open_shell()  -> interactive PTY channel fed into the VTE terminal
  - sftp()        -> SFTP subsystem for the file-transfer helper
  - run()         -> short exec channels for side-queries (cwd, ps, mysql -e)
"""
import base64
import os
import shlex
import socket
import stat
import threading
import paramiko


def _is_live_agent(path):
    try:
        if not path or not stat.S_ISSOCK(os.stat(path).st_mode):
            return False
    except OSError:
        return False
    try:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(0.3)
        s.connect(path)
        s.close()
        return True
    except OSError:
        return False


def _agent_key_count(path):
    """How many identities the agent at `path` holds, or None if unreachable.
    (Listing keys never triggers a passphrase/pinentry prompt.)"""
    if not _is_live_agent(path):
        return None
    old = os.environ.get("SSH_AUTH_SOCK")
    os.environ["SSH_AUTH_SOCK"] = path
    try:
        agent = paramiko.Agent()
        n = len(agent.get_keys())
        try:
            agent.close()
        except Exception:
            pass
        return n
    except Exception:
        return None
    finally:
        if old is None:
            os.environ.pop("SSH_AUTH_SOCK", None)
        else:
            os.environ["SSH_AUTH_SOCK"] = old


def ensure_ssh_agent():
    """Point SSH_AUTH_SOCK at the ssh-agent that actually holds keys.

    Launched from a desktop/panel menu the app inherits the session's
    SSH_AUTH_SOCK, which on many desktops is a live but *empty* gpg-agent /
    gnome-keyring socket. paramiko then finds no identities and falls back to
    passphrase-protected key files (a password prompt). Rank the known agent
    sockets and adopt one that holds keys, preferring the user's dedicated
    fixed-path agent, then the inherited socket."""
    dedicated = os.path.expanduser("~/.ssh/ssh-agent.sock")
    cur = os.environ.get("SSH_AUTH_SOCK")
    xdg = os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
    live, seen = [], set()
    for p in (dedicated, cur,
              os.path.join(xdg, "ssh-agent.socket"),
              os.path.join(xdg, "gnupg/S.gpg-agent.ssh"),
              os.path.join(xdg, "keyring/ssh")):
        if not p or p in seen:
            continue
        seen.add(p)
        n = _agent_key_count(p)
        if n is not None:
            live.append((p, n))
    if not live:
        return cur
    # has-keys first, then the dedicated agent, then the inherited one, then count
    best = max(live, key=lambda it: (it[1] > 0, it[0] == dedicated, it[0] == cur, it[1]))[0]
    os.environ["SSH_AUTH_SOCK"] = best
    return best


def agent_auth_hint():
    """A short explanation to show when key auth fails because no agent key was
    reachable — the usual cause when the app is launched from a desktop menu
    (especially as a Flatpak) and never inherits the shell's SSH_AUTH_SOCK.
    Returns '' when the agent does hold keys (so the failure is something else)."""
    if (_agent_key_count(os.environ.get("SSH_AUTH_SOCK")) or 0) > 0:
        return ""
    if os.path.exists("/.flatpak-info"):
        return ("No ssh-agent key reached the sandbox. Launched from a menu, the "
                "Flatpak may not inherit your agent — run a fixed-path agent at "
                "~/.ssh/ssh-agent.sock, or export SSH_AUTH_SOCK to the desktop "
                "session, then reopen sshTIK.")
    return ("No ssh-agent key was available — load your key with `ssh-add`, or "
            "check that SSH_AUTH_SOCK points at your agent.")


def _public_blob(path):
    """The public half of the key file at `path` (as the agent identifies it),
    or None. Never needs the passphrase: it comes from `path`.pub, or from the
    unencrypted header of an OpenSSH-format private key."""
    path = os.path.expanduser(path)
    try:
        with open(path + ".pub") as f:
            return base64.b64decode(f.read().split()[1])
    except (OSError, ValueError, IndexError):
        pass
    try:
        with open(path) as f:
            lines = f.read().split("-----BEGIN OPENSSH PRIVATE KEY-----")[1]
        data = base64.b64decode("".join(lines.split("-----END")[0].split()))
        magic = b"openssh-key-v1\0"
        if not data.startswith(magic):
            return None
        m = paramiko.Message(data[len(magic):])
        m.get_string(), m.get_string(), m.get_string()  # cipher, kdf, kdf options
        return m.get_string() if m.get_int() == 1 else None
    except (OSError, ValueError, IndexError):
        return None


def choose_keys(key_filename, identities_only=False):
    """How to offer keys, as keyword arguments for paramiko's connect().

    paramiko offers every agent key in the order they were loaded. With a few
    keys loaded, a server with a low MaxAuthTries hangs up before the right one
    is reached, and the user is asked for a passphrase the agent already has.
    So, like ssh, offer the agent key that matches the configured IdentityFile
    first, and with IdentitiesOnly offer nothing that isn't configured."""
    everything = {"allow_agent": True, "look_for_keys": True}
    names = [key_filename] if isinstance(key_filename, str) else list(key_filename or [])
    blobs = [_public_blob(n) for n in names]
    wanted = [b for b in blobs if b]
    if not wanted:
        return everything
    try:
        held = {k.asbytes(): k for k in paramiko.Agent().get_keys()}
    except Exception:
        return everything
    found = [held[b] for b in wanted if b in held]
    # Only one key can go first. If several are configured and loaded, or one of
    # the files can't be identified, the agent has to offer the rest.
    strict = identities_only and len(found) <= 1 and None not in blobs
    how = {"allow_agent": not strict, "look_for_keys": not identities_only}
    if found:
        how["pkey"] = found[0]
    return how


class _LockingSFTP:
    """Serialises access to a paramiko SFTPClient across threads.

    paramiko multiplexes one channel per SFTPClient and is not safe for
    concurrent callers: two operations interleaving their packets desync the
    stream and can bring down the whole transport. Every public method is
    proxied under a single lock, and a dropped channel is transparently
    reopened."""
    def __init__(self, factory):
        self._factory = factory
        self._sftp = None
        self._lock = threading.RLock()

    def _client(self):
        chan = self._sftp.get_channel() if self._sftp is not None else None
        if self._sftp is None or chan is None or chan.closed:
            self._sftp = self._factory()
        return self._sftp

    def __getattr__(self, name):
        def method(*args, **kwargs):
            with self._lock:
                return getattr(self._client(), name)(*args, **kwargs)
        return method

    def close(self):
        with self._lock:
            if self._sftp is not None:
                try:
                    self._sftp.close()
                finally:
                    self._sftp = None


def parse_proxyjump(spec):
    """ProxyJump / `ssh -J` value -> [(host, user, port)], first hop first.
    Each entry is [user@]host[:port] or ssh://[user@]host[:port]; "none" -> []."""
    if not spec or spec.strip().lower() == "none":
        return []
    hops = []
    for entry in spec.split(","):
        entry = entry.strip()
        if entry.startswith("ssh://"):
            entry = entry[len("ssh://"):].rstrip("/")
        user, _, hostport = entry.rpartition("@")
        if hostport.startswith("["):            # [v6addr]:port
            host, _, rest = hostport[1:].partition("]")
            port = rest[1:] if rest.startswith(":") else None
        elif hostport.count(":") == 1:
            host, port = hostport.split(":")
        else:
            host, port = hostport, None
        if host:
            hops.append((host, user or None, int(port) if port else None))
    return hops


def resolve_ssh_config(host, user=None, port=None):
    """Apply ~/.ssh/config (HostName/User/Port/IdentityFile/ProxyJump/
    ProxyCommand) to explicit args. Explicit args win over the config file."""
    cfg = paramiko.SSHConfig()
    path = os.path.expanduser("~/.ssh/config")
    if os.path.exists(path):
        with open(path) as f:
            cfg.parse(f)
    h = cfg.lookup(host)
    jumps = parse_proxyjump(h.get("proxyjump"))
    if jumps and jumps[0][0] in (host, h.get("hostname")):
        jumps = []  # e.g. `Host *  ProxyJump bastion` also matching the bastion itself
    return {
        "hostname": h.get("hostname", host),
        "user": user or h.get("user"),
        "port": int(port or h.get("port", 22)),
        "key_filename": h.get("identityfile"),
        "identities_only": h.get("identitiesonly", "no").lower() == "yes",
        "proxyjump": jumps,
        "proxycommand": None if jumps else h.get("proxycommand"),
    }


def open_jumps(hops, connect):
    """Connect a ProxyJump chain: `connect(host, user, port, via)` opens each
    hop through the previous one. Returns the list of connections (last one is
    the `via` for the target), or None if `connect` returned None (cancelled);
    hops already opened are closed on cancel or error."""
    chain = []
    try:
        for host, user, port in hops:
            conn = connect(host, user, port, chain[-1] if chain else None)
            if conn is None:
                close_all(chain)
                return None
            chain.append(conn)
    except Exception:
        close_all(chain)
        raise
    return chain


def close_all(conns):
    for c in reversed(conns):
        try:
            c.close()
        except Exception:
            pass


class SSHConnection:
    def __init__(self, host, user=None, port=None, password=None, key_filename=None,
                 timeout=15, via=None, resolved=None, jumps=None):
        """`via`: an existing SSHConnection to tunnel through (like ProxyJump).
        `resolved`: {"hostname","user","port"} already resolved on the via host
        (so the via host's ~/.ssh/config applies, not ours).
        `jumps`: ProxyJump hops (ending in `via`) this connection owns and
        closes with itself. With no `via`, ProxyJump/ProxyCommand from
        ~/.ssh/config are honoured here."""
        ensure_ssh_agent()  # so agent keys work even when launched from a menu
        r = resolved or resolve_ssh_config(host, user, port)
        self.host = host
        self.hostname = r["hostname"]
        self.user = r["user"]
        self.port = int(r["port"] or 22)
        self.jumps = list(jumps or [])
        opened = []  # hops opened here, closed again if this connect fails
        sock = None
        if via is None and resolved is None:
            if r.get("proxyjump"):
                opened = open_jumps(r["proxyjump"], lambda h, u, p, v: SSHConnection(
                    h, user=u, port=p, timeout=timeout, via=v))
                self.jumps += opened
                via = opened[-1]
            elif r.get("proxycommand"):
                sock = paramiko.ProxyCommand(r["proxycommand"])
        self.via = via
        try:
            if via is not None:
                sock = via.transport.open_channel(
                    "direct-tcpip", (self.hostname, self.port), ("127.0.0.1", 0), timeout=timeout)
            keys = key_filename or r.get("key_filename")
            self._client = paramiko.SSHClient()
            self._client.load_system_host_keys()
            self._client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
            self._client.connect(
                self.hostname, port=self.port, username=self.user, password=password,
                key_filename=keys, timeout=timeout, sock=sock,
                **choose_keys(keys, r.get("identities_only", False)),
            )
        except Exception:
            if sock is not None:
                sock.close()
            close_all(opened)
            raise
        self.transport = self._client.get_transport()
        self.transport.set_keepalive(30)
        self._sftp = None
        self.shell_pid = None  # remote PID of the interactive shell, set by Terminal

    # ---- channels -------------------------------------------------------
    def open_shell(self, term="xterm-256color", cols=80, rows=24):
        chan = self.transport.open_session()
        chan.get_pty(term=term, width=cols, height=rows)
        chan.invoke_shell()
        return chan

    def sftp(self):
        if self._sftp is None:
            self._sftp = _LockingSFTP(self._open_sftp)
        return self._sftp

    def _open_sftp(self):
        """Open SFTP, turning paramiko's cryptic 'EOF during negotiation' (the
        server's sftp subsystem never started) into an actionable message."""
        try:
            return self._client.open_sftp()
        except Exception as e:
            raise RuntimeError(
                f"SFTP subsystem unavailable on {self.host}: {e}. Check "
                "'Subsystem sftp' in the server's sshd_config (reconnect if you "
                "changed it server-side).") from e

    def run(self, cmd, timeout=10, input=None):
        """Run a command on a fresh exec channel. Returns (rc, stdout, stderr).
        `input` (str or bytes) is written to the command's stdin — used to pipe
        a mysqldump into `mysql` on this host."""
        stdin, stdout, stderr = self._client.exec_command(cmd, timeout=timeout)
        if input is not None:
            if isinstance(input, str):
                input = input.encode()
            stdin.write(input)
            stdin.flush()
            stdin.channel.shutdown_write()
        out = stdout.read().decode(errors="replace")
        err = stderr.read().decode(errors="replace")
        return stdout.channel.recv_exit_status(), out, err

    # ---- side-channel introspection ------------------------------------
    def discover_shell_pid(self, attempts=10, delay=0.2):
        """Find the interactive shell of this connection without typing into it.

        All channels of one SSH connection are children of the same
        per-connection sshd process, so from an exec channel $PPID is that
        sshd and the child that owns a pty is our shell."""
        import time
        for _ in range(attempts):
            rc, out, _ = self.run("ps -o pid=,tty= --ppid $PPID 2>/dev/null")
            for line in out.splitlines():
                parts = line.split()
                if len(parts) == 2 and parts[1].startswith(("pts", "tty")) and parts[0].isdigit():
                    self.shell_pid = int(parts[0])
                    return self.shell_pid
            time.sleep(delay)
        return None

    def shell_cwd(self):
        """Current directory of the interactive shell (needs shell_pid)."""
        if not self.shell_pid:
            return None
        rc, out, _ = self.run(f"readlink /proc/{self.shell_pid}/cwd")
        return out.strip() if rc == 0 and out.strip() else None

    def foreground_process(self):
        """(pid, comm, argv) of the shell's foreground child, or None.

        Used by the DB helper to detect a running `mysql`/`mariadb` client
        and recover its -u/-h/-P/database args.
        """
        if not self.shell_pid:
            return None
        # tpgid = foreground process group of the shell's controlling tty
        rc, out, _ = self.run(
            f"awk '{{print $8}}' /proc/{self.shell_pid}/stat")
        if rc != 0:
            return None
        tpgid = out.strip()
        if not tpgid.isdigit() or int(tpgid) == self.shell_pid:
            return None
        rc, out, _ = self.run(
            f"cat /proc/{tpgid}/comm; tr '\\0' '\\n' < /proc/{tpgid}/cmdline")
        if rc != 0:
            return None
        lines = out.splitlines()
        return int(tpgid), lines[0], lines[1:]

    # ---- nested ssh ("follow the hop") -----------------------------------
    def hop_target(self):
        """If the shell's foreground process is an `ssh` client, return
        {"hostname","user","port","label"} resolved with *this* host's ssh
        config (`ssh -G`), plus the ssh client's pid. Else None."""
        fg = self.foreground_process()
        if not fg or fg[1] != "ssh":
            return None
        pid, _, argv = fg
        args = [a for a in argv[1:] if a not in ("-G",)]
        rc, out, _ = self.run("ssh -G " + " ".join(shlex.quote(a) for a in args))
        if rc != 0:
            return None
        cfg = dict(line.split(None, 1) for line in out.splitlines() if " " in line)
        # first non-option arg is the destination; skip values of options that take one
        takes_value = set("bcDEeFIiJLlmOopQRSWw")
        label, it = None, iter(args)
        for a in it:
            if a.startswith("-") and len(a) == 2 and a[1] in takes_value:
                next(it, None)
            elif not a.startswith("-"):
                label = a; break
        label = (label or cfg.get("hostname", "?")).split("@")[-1]
        return {"hostname": cfg.get("hostname"), "user": cfg.get("user"),
                "port": int(cfg.get("port", 22)), "label": label, "ssh_pid": pid}

    def my_addresses(self, ssh_pid=None):
        """Names this host might appear as in `who` on a machine it ssh'd into."""
        cmd = "hostname; hostname -s 2>/dev/null; hostname -f 2>/dev/null"
        if ssh_pid:
            cmd += f"; ss -tnp 2>/dev/null | awk '/pid={ssh_pid},/{{print $4}}' | sed 's/:[0-9]*$//'"
        _, out, _ = self.run(cmd)
        return {a.strip() for a in out.splitlines() if a.strip()}

    def find_session_shell(self, from_names):
        """On this host, locate the interactive shell of the ssh session that
        came from one of `from_names` (newest wins); fall back to the newest
        session of this user. Sets and returns shell_pid."""
        script = r"""
who | awk -v u="$(id -un)" '$1==u {from=$NF; gsub(/[()]/,"",from); print $2, $3" "$4, from}' | sort -k2,3 -r
"""
        _, out, _ = self.run(script)
        sessions = [line.split(None, 2) for line in out.splitlines() if line.strip()]
        if not sessions:
            # no utmp entry (containers, some sshd configs): newest interactive shell on a pty
            _, out, _ = self.run(
                "ps -u \"$(id -un)\" -o pid=,tty=,comm= --sort=-start_time | "
                "awk '$2 ~ /^pts/ && $3 ~ /^(bash|zsh|sh|fish|dash|ksh)$/ {print $1; exit}'")
            pid = out.strip()
            self.shell_pid = int(pid) if pid.isdigit() else None
            return self.shell_pid
        match = [s for s in sessions if len(s) > 2 and s[2].split(":")[0] in from_names]
        tty = (match or sessions)[0][0]
        # the login shell is the process on that tty whose parent is sshd
        rc, out, _ = self.run(
            f"for p in $(ps -o pid= -t {shlex.quote(tty)}); do "
            f"pp=$(ps -o ppid= -p $p | tr -d ' '); c=$(ps -o comm= -p $pp 2>/dev/null); "
            f"case \"$c\" in sshd*) echo $p; break;; esac; done")
        pid = out.strip().split()[0] if out.strip() else ""
        if not pid.isdigit():
            _, out, _ = self.run(f"ps -o pid= -t {shlex.quote(tty)} | head -1")
            pid = out.strip()
        self.shell_pid = int(pid) if pid.isdigit() else None
        return self.shell_pid

    def alive(self):
        return self.transport is not None and self.transport.is_active()

    def close(self):
        if self._sftp:
            self._sftp.close()
        self._client.close()
        close_all(self.jumps)
