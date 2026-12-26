"""Private, version-independent ops paths and small atomic metadata files."""

import json
import os
import re
import stat
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

from .config import _absolute
from .paths import _PROTECTED, _crosses, _open_directory, _overlap

VPS = Path("/opt/quant")
ENVS = ("api", "pilot", "exchange")
MODES = ("DISABLED", "SIMULATION")
UNITS = ("quant-api-observer.service", "quant-pilot-burnin.service")


class OpsError(Exception):
    """Only constant, public error codes may cross the CLI boundary."""


def directory(raw: str, *, create: bool = False) -> Path:
    path = _absolute(raw)
    if _crosses(path, _PROTECTED) or not re.fullmatch(r"/[a-zA-Z0-9_./+-]+", raw):
        raise OpsError("UNSAFE_PATH")
    with _open_directory(path, create=create, missing_ok=not create):
        pass
    return path


def regular(path: Path, *, private: bool = False) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise OpsError("UNSAFE_FILE")
    if private and stat.S_IMODE(info.st_mode) != 0o600:
        raise OpsError("PRIVATE_FILE_PERMISSIONS")
    return True


def write(path: Path, data: str, *, exclusive: bool = False) -> None:
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", delete=False) as f:
        tmp = Path(f.name)
        try:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
            if exclusive:
                os.link(tmp, path)
            else:
                tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)


def env_values(path: Path) -> dict[str, str]:
    if not regular(path, private=True):
        raise OpsError("ENV_MISSING")
    values = {}
    for line in path.read_text().splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        key, sep, value = line.partition("=")
        if not sep or key in values or not re.fullmatch("[A-Z][A-Z0-9_]*", key):
            raise OpsError("ENV_INVALID")
        values[key] = value.strip().strip("\"'")
    return values


def pin_name(pin: str) -> str:
    if not re.fullmatch(r"[a-f0-9]{40,64}", pin):
        raise OpsError("INVALID_RELEASE_PIN")
    return pin


@dataclass(frozen=True)
class Layout:
    root: Path
    state: Path
    config: Path
    profile: str
    current: str = ""
    previous: str = ""
    mode: str = "DISABLED"
    running: bool = False

    @property
    def run(self) -> Path:
        return self.root / "run"

    @property
    def python(self) -> str:
        venv = self.root / "venv"
        directory(str(venv / "bin"))
        return str(venv / "bin/python") if venv.exists() else sys.executable

    def release(self, pin: str) -> Path:
        return directory(str(self.root / "releases" / pin_name(pin)))

    def align_owner(self, path: Path, *, shared: bool = False, private: bool = False) -> None:
        """Reapply service ownership after atomic replacements on a root VPS install."""
        if self.root != VPS or os.geteuid() != 0:
            return
        import pwd

        account = pwd.getpwnam("quant")
        if private and not regular(path, private=True):
            raise OpsError("PRIVATE_FILE_MISSING")
        os.chown(path, 0 if shared else account.pw_uid, account.pw_gid, follow_symlinks=False)
        if not private:
            path.chmod(0o750 if shared else 0o700)

    def save(self) -> None:
        data = {
            "profile": self.profile,
            "state_root": str(self.state),
            "current": self.current,
            "previous": self.previous,
            "mode": self.mode,
            "running": self.running,
        }
        write(self.root / "release_state.json", json.dumps(data, sort_keys=True) + "\n")

        self.align_owner(self.root / "release_state.json", private=True)

    @classmethod
    def load(
        cls,
        root: str | None,
        state_root: str | None = None,
        profile: str | None = None,
        *,
        install: bool = False,
    ) -> "Layout":
        dev = Path.home() / ".local/share/quant/app"
        if not root:
            root = str(dev if profile == "dev" or (not profile and dev.exists()) else VPS)
        app = directory(root)
        if app.is_relative_to("/etc/systemd/system") or app.is_relative_to("/etc/quant"):
            raise OpsError("UNSAFE_APP_ROOT")
        meta = app / "release_state.json"
        data = json.loads(meta.read_text()) if regular(meta, private=True) else {}
        if not data and not install:
            raise OpsError("NOT_INSTALLED")
        profile = profile or data.get("profile")
        default = "/var/lib/quant/state" if app == VPS else str(app / "state")
        state = directory(state_root or data.get("state_root", default))
        config = Path("/etc/quant") if app == VPS else app / "etc"
        if profile not in ("vps", "dev") or (app == VPS and profile != "vps"):
            raise OpsError("INVALID_PROFILE")
        if data and (data["profile"] != profile or data["state_root"] != str(state)):
            raise OpsError("INSTALLATION_MISMATCH")
        if state.is_relative_to("/etc/systemd/system") or state.is_relative_to("/etc/quant"):
            raise OpsError("UNSAFE_STATE_ROOT")
        if state == app or app.is_relative_to(state):
            raise OpsError("STATE_OVERLAP")
        for path in (
            config,
            app / "run",
            app / "releases",
            app / "systemd",
            app / "venv",
            app / "current",
            app / "previous",
        ):
            if _overlap(state, path):
                raise OpsError("STATE_OVERLAP")
            if path.name not in ("current", "previous"):
                directory(str(path))
        layout = cls(
            app,
            state,
            config,
            profile,
            data.get("current", ""),
            data.get("previous", ""),
            data.get("mode", "DISABLED"),
            data.get("running", False),
        )
        for path in (app, config, layout.run, app / "releases"):
            if path.exists() and path.stat().st_mode & 0o022:
                raise OpsError("WRITABLE_BY_OTHER_USERS")
        if (
            layout.mode not in MODES
            or type(layout.running) is not bool
            or (data and not layout.current)
        ):
            raise OpsError("INVALID_RELEASE_STATE")
        for name, pin in (("current", layout.current), ("previous", layout.previous)):
            link = app / name
            if pin:
                target = layout.release(pin)
                if not target.is_dir() or link.readlink() != target.relative_to(app):
                    raise OpsError("RELEASE_POINTER_MISMATCH")
            elif link.is_symlink() or link.exists():
                raise OpsError("UNMANAGED_POINTER")
        return layout
