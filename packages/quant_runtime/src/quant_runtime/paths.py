"""Resolve Legacy, Linux Standard, and user-level WSL2 filesystem paths."""

import os
import stat
from collections.abc import Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from itertools import combinations
from pathlib import Path

from .config import RuntimeConfig, RuntimeConfigError, _absolute

_HISTORY = "public_history_4h.json"
DELIVERY_OUTBOX_DB = "bridge_outbox.sqlite"
RADAR_OPS_DB = "radar_ops.sqlite"
WORKSPACE_STATE_DB = "workspace_state.sqlite"
_PROTECTED = frozenset({
    ".git", ".hermes", ".quant-research-data", "holdout", "final_holdout", "final_holdout.sqlite", "dev_research",
    "dev_research.sqlite", "research", "research.sqlite", "quant_research", "research_offline",
})
_HERMES_FORBIDDEN = _PROTECTED - {".hermes"}
_DIRECTORY_FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)


def _overlap(first, second):
    return first.is_relative_to(second) or second.is_relative_to(first)


def _crosses(path: Path, forbidden: frozenset[str]) -> bool:
    return any(
        part.casefold() in forbidden
        or part.casefold().startswith((".quant-research", "final_holdout", "dev_research"))
        for part in path.parts
    )


@contextmanager
def _open_directory(path, *, parent=None, create=False, missing_ok=False):
    """Walk without following symlinks, including for paths being created."""
    fd = os.open(path.anchor, _DIRECTORY_FLAGS) if parent is None else os.dup(parent)
    parts = path.parts[1:] if parent is None else path.parts
    try:
        for name in parts:
            if create:
                try:
                    os.mkdir(name, mode=0o700, dir_fd=fd)
                except FileExistsError:
                    pass
            try:
                child = os.open(name, _DIRECTORY_FLAGS, dir_fd=fd)
            except FileNotFoundError:
                if missing_ok:
                    break
                raise
            os.close(fd)
            fd = child
        else:
            yield fd
            return
        yield None
    except OSError:
        raise RuntimeConfigError("runtime directory is missing, inaccessible, or unsafe") from None
    finally:
        os.close(fd)


@dataclass(frozen=True, slots=True)
class HermesPaths:
    """Version-independent logical entry points and state roots for Hermes runtime."""

    install_root: Path
    releases: Path
    home: Path
    plugins: Path
    callback_socket: Path
    runs_port: int = 8642
    systemd_unit: str = "hermes-gateway.service"

    @property
    def feishu_plugin(self) -> Path:
        return self.plugins / "feishu"

    @property
    def release_state(self) -> Path:
        return self.home / "quant-release-state.json"


def _resolve_hermes(
    config: RuntimeConfig, *, root: Path | None, state_base: Path | None, run: Path
) -> HermesPaths | None:
    if config.hermes is None:
        return None
    h = config.hermes
    if config.profile == "linux_standard":
        base = Path("/") if root is None else root
        install_root = h.get("install_root", base / "usr/local/lib/hermes-agent")
        releases = h.get("releases", base / "opt/hermes/releases")
        home = h.get("home", base / "var/lib/hermes")
        callback_socket = h.get("callback_socket", run / "sockets/feishu-callback.sock")
    elif config.profile == "wsl2":
        assert state_base is not None
        install_root = h.get("install_root", state_base / "hermes/current")
        releases = h.get("releases", state_base / "hermes/releases")
        home = h.get("home", state_base / "hermes/home")
        callback_socket = h.get("callback_socket", run / "sockets/feishu-callback.sock")
    else:
        install_root = h.get("install_root", Path("/usr/local/lib/hermes-agent"))
        releases = h.get("releases", install_root.parent / "hermes-releases")
        home = h.get("home", Path("/root/.hermes"))
        callback_socket = h.get("callback_socket", Path("/run/quant-feishu-unified/callback.sock"))
    plugins = h.get("plugins", home / "plugins")
    return HermesPaths(
        install_root=install_root,
        releases=releases,
        home=home,
        plugins=plugins,
        callback_socket=callback_socket,
        runs_port=int(h.get("runs_port", 8642)),
        systemd_unit=str(h.get("systemd_unit", "hermes-gateway.service")),
    )


@dataclass(frozen=True, slots=True, repr=False)
class RuntimePaths:
    profile: str
    app: Path
    config: Path
    operator: Path
    radar: Path
    workspace: Path
    delivery: Path
    cache: Path
    logs: Path
    run: Path
    python_env: Path
    public_history: Path
    credentials_directory: Path | None
    hermes: HermesPaths | None = None

    @classmethod
    def from_config(
        cls, config: RuntimeConfig, *, environ: Mapping[str, str] | None = None
    ) -> "RuntimePaths":
        """Resolve paths without accessing the filesystem."""
        raw_doc: dict[str, object] = {
            "schema": config.schema, "profile": config.profile, "environment": config.environment,
            "paths": {key: str(value) for key, value in config.paths.items()},
            "credentials_mode": config.credentials_mode,
        }
        if config.hermes is not None:
            raw_doc["hermes"] = {
                key: (str(value) if isinstance(value, Path) else value)
                for key, value in config.hermes.items()
            }
        config = RuntimeConfig.from_mapping(raw_doc)
        env = os.environ if environ is None else environ
        injected = env.get("CREDENTIALS_DIRECTORY")
        credentials = _absolute(injected) if injected and config.profile != "wsl2" else None
        if config.profile == "legacy":
            hermes = _resolve_hermes(config, root=None, state_base=None, run=config.paths["run"])
            paths = cls(config.profile, **config.paths, credentials_directory=credentials, hermes=hermes)
        else:
            root = None
            state_base = None
            if config.profile == "linux_standard":
                root = config.paths.get("root", Path("/"))
                app, conf, state = root / "opt/quant", root / "etc/quant", root / "var/lib/quant"
                cache, logs, run = root / "var/cache/quant", root / "var/log/quant", root / "run/quant"
            elif config.profile == "wsl2":
                home = _absolute(env.get("HOME"))
                state_base = _absolute(env.get("XDG_DATA_HOME") or str(home / ".local/share"))
                conf = _absolute(env.get("XDG_CONFIG_HOME") or str(home / ".config")) / "quant"
                state = state_base / "quant"
                cache = _absolute(env.get("XDG_CACHE_HOME") or str(home / ".cache")) / "quant"
                state_home = _absolute(env.get("XDG_STATE_HOME") or str(home / ".local/state"))
                logs = state_home / "quant/log"
                runtime = env.get("XDG_RUNTIME_DIR")
                run = _absolute(runtime) / "quant" if runtime else state_home / "quant/run"
                app, credentials = state / "app", conf / "credentials"
            else:
                raise RuntimeConfigError("unsupported runtime profile")
            hermes = _resolve_hermes(config, root=root, state_base=state_base, run=run)
            paths = cls(
                config.profile, app, conf, state / "operator", state / "radar",
                state / "workspace", state / "delivery", cache / "rolling", logs, run,
                app / "current/venv", state / "workspace" / _HISTORY, credentials, hermes,
            )
        paths._validate_relationships()
        return paths

    @classmethod
    def configured(cls) -> "RuntimePaths | None":
        """Resolve the explicit process binding, if supplied."""
        path = os.environ.get("QUANT_RUNTIME_CONFIG")
        return cls.from_config(RuntimeConfig.from_file(path)) if path else None

    @property
    def policies(self) -> Path:
        return self.config if self.profile == "legacy" else self.config / "policies"

    @property
    def runtime_config(self) -> Path:
        return self.config / "runtime.json"

    @property
    def legacy_operator_config(self) -> Path | None:
        return self.operator / "config.json" if self.profile == "legacy" else None

    @property
    def bin(self) -> Path:
        return (self.python_env if self.profile == "legacy" else self.app) / "bin"

    @property
    def releases(self) -> Path | None:
        return None if self.profile == "legacy" else self.app / "releases"

    @property
    def current(self) -> Path | None:
        return None if self.profile == "legacy" else self.app / "current"

    @property
    def locks(self) -> Path | None:
        return None if self.profile == "legacy" else self.run / "locks"

    @property
    def sockets(self) -> Path | None:
        return None if self.profile == "legacy" else self.run / "sockets"

    @property
    def delivery_outbox_db(self) -> Path:
        return self.operator / DELIVERY_OUTBOX_DB

    @property
    def radar_ops_db(self) -> Path:
        return self.radar / RADAR_OPS_DB

    @property
    def workspace_state_db(self) -> Path:
        return self.workspace / WORKSPACE_STATE_DB

    def _roots(self):
        roots = {
            name: getattr(self, name)
            for name in ("app", "config", "operator", "radar", "workspace", "delivery",
                         "cache", "logs", "run")
        }
        if self.profile == "legacy":
            roots["python_env"] = self.python_env
        if self.credentials_directory is not None:
            roots["credentials_directory"] = self.credentials_directory
        return roots

    def _validate_relationships(self):
        roots = self._roots()
        legacy = self.profile == "legacy"
        workspace = (self.operator, self.workspace) if legacy else (self.workspace,)
        if self.public_history.name != _HISTORY or self.public_history.parent not in workspace:
            raise RuntimeConfigError("public history must be the configured workspace or Legacy projection")
        for path in (*roots.values(), self.public_history):
            _absolute(str(path))
            if _crosses(path, _PROTECTED):
                raise RuntimeConfigError("runtime path crosses a protected namespace")
        for (name, first), (other, second) in combinations(roots.items(), 2):
            if not _overlap(first, second):
                continue
            if (self.profile == "wsl2" and {name, other} == {"config", "credentials_directory"}
                    and self.credentials_directory == self.config / "credentials"):
                continue
            if legacy:
                if first == second and {name, other} in (
                    {"app", "config"}, {"operator", "delivery"}, {"workspace", "delivery"},
                ):
                    continue
                if {name, other} == {"radar", "cache"} and self.cache == self.radar / "radar-v2/live_public":
                    continue
            raise RuntimeConfigError("runtime paths overlap")
        if self.hermes is not None:
            h = self.hermes
            for path in (h.install_root, h.releases, h.home, h.plugins, h.callback_socket):
                _absolute(str(path))
                if _crosses(path, _HERMES_FORBIDDEN):
                    raise RuntimeConfigError("hermes runtime path crosses a protected namespace")
            for h_path in (h.install_root, h.releases, h.home, h.plugins):
                for q_name, q_path in roots.items():
                    if q_name == "run":
                        continue
                    if _overlap(h_path, q_path):
                        raise RuntimeConfigError("hermes runtime path overlaps QUANT runtime root")
            if _overlap(h.install_root, h.home) or _overlap(h.releases, h.home):
                raise RuntimeConfigError("hermes install/releases paths must not overlap hermes home")

    def _layout_directories(self):
        dirs = [
            self.app / "releases", self.bin, self.config / "policies", self.config / "feishu",
            self.operator, self.radar, self.workspace, self.delivery, self.cache, self.logs,
            self.run / "locks", self.run / "sockets",
        ]
        if self.hermes is not None:
            dirs.extend([self.hermes.releases, self.hermes.home, self.hermes.plugins])
        return tuple(dirs)

    def validate(self, *, require_existing: bool = False) -> None:
        """Check relationships and directory metadata, without opening files."""
        self._validate_relationships()
        directories = set(self._roots().values())
        if self.profile != "legacy":
            directories.update(self._layout_directories())
        for path in sorted(directories):
            with _open_directory(path, missing_ok=not require_existing) as fd:
                if fd is not None and self.profile == "wsl2" and path == self.credentials_directory:
                    info = os.fstat(fd)
                    if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) not in (0o500, 0o700):
                        raise RuntimeConfigError("WSL2 credentials directory must be owner-only")
        for path in (self.public_history, self.runtime_config, self.legacy_operator_config):
            if path is None:
                continue
            with _open_directory(path.parent, missing_ok=True) as fd:
                if fd is None:
                    continue
                try:
                    info = os.stat(path.name, dir_fd=fd, follow_symlinks=False)
                except FileNotFoundError:
                    continue
                if not stat.S_ISREG(info.st_mode):
                    raise RuntimeConfigError("runtime file path collides with an unsafe entry")

    def ensure_layout(self, *, root: str | Path) -> None:
        """Explicitly create managed directories below an existing trusted root."""
        if self.profile == "legacy":
            raise RuntimeConfigError("Legacy runtime directories must already be provisioned")
        root = _absolute(str(root), allow_root=True)
        directories = self._layout_directories()
        if any(path == root or not path.is_relative_to(root) for path in directories):
            raise RuntimeConfigError("runtime layout falls outside the supplied root")
        self.validate()
        with _open_directory(root) as fd:
            for path in directories:
                with _open_directory(path.relative_to(root), parent=fd, create=True):
                    pass
