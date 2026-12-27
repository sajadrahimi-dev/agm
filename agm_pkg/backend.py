from __future__ import annotations

import json
import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

SERVICE_NAME = "gemini"
ACCOUNT_NAME = "antigravity"
UNIFIED_ACCOUNT_NAME = "antigravity-unified"
ACCOUNT_NAMES = (UNIFIED_ACCOUNT_NAME, ACCOUNT_NAME)
SECRET_LABEL = "Password for 'antigravity' on 'gemini'"
SECRET_SCHEMA = "org.freedesktop.Secret.Generic"

SCOPE_FILE = Path.home() / ".config" / "antigravity" / "credential-user-scope"


def _secret_label(account_name: str) -> str:
    return f"Password for '{account_name}' on '{SERVICE_NAME}'"


def is_unified_secret(secret: str) -> bool:
    try:
        data = json.loads(secret)
        return isinstance(data, dict) and bool(data.get("unified"))
    except Exception:
        return False


def is_termux() -> bool:
    prefix = os.environ.get("PREFIX", "")
    return "com.termux" in prefix or os.path.exists("/data/data/com.termux")


def has_display() -> bool:
    return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


def find_agy_binary() -> Optional[str]:
    found = shutil.which("agy")
    if found:
        return found
    for candidate in (
        Path.home() / ".local" / "bin" / "agy",
        Path("/usr/local/bin/agy"),
        Path(os.environ.get("PREFIX", "/usr")) / "bin" / "agy",
    ):
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def is_antigravity_gui_running() -> bool:
    singleton = Path.home() / ".config" / "Antigravity" / "SingletonLock"
    if singleton.is_symlink() or singleton.exists():
        try:
            target = os.readlink(singleton)
            pid_str = target.rsplit("-", 1)[-1]
            if pid_str.isdigit():
                os.kill(int(pid_str), 0)
                return True
        except OSError:
            pass
    return False


@dataclass
class CredentialSnapshot:

    secret: str
    user_scope: Optional[str] = None


class CredentialBackend:

    name: str = "base"

    def is_available(self) -> bool:
        raise NotImplementedError

    def read_secret(self) -> Optional[str]:
        raise NotImplementedError

    def write_secret(self, secret: str) -> None:
        raise NotImplementedError

    def delete_secret(self) -> None:
        raise NotImplementedError

    def read_snapshot(self) -> Optional[CredentialSnapshot]:
        secret = self.read_secret()
        if not secret:
            return None
        scope = None
        if SCOPE_FILE.is_file():
            try:
                scope = SCOPE_FILE.read_text(encoding="utf-8")
            except OSError:
                scope = None
        return CredentialSnapshot(secret=secret, user_scope=scope)

    def write_snapshot(self, snapshot: CredentialSnapshot) -> None:
        self.write_secret(snapshot.secret)
        if snapshot.user_scope is not None:
            SCOPE_FILE.parent.mkdir(parents=True, exist_ok=True)
            os.chmod(SCOPE_FILE.parent, 0o700)
            tmp = SCOPE_FILE.with_suffix(".tmp")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                os.write(fd, snapshot.user_scope.encode("utf-8"))
            finally:
                os.close(fd)
            os.replace(tmp, SCOPE_FILE)

    def clear_snapshot(self) -> None:
        self.delete_secret()
        if SCOPE_FILE.is_file():
            try:
                SCOPE_FILE.unlink()
            except OSError:
                pass


class SecretStorageBackend(CredentialBackend):

    name = "secretstorage (Linux Keyring)"

    def _get_collection(self):
        import secretstorage

        bus = secretstorage.dbus_init()
        col = secretstorage.get_default_collection(bus)
        if col.is_locked():
            col.unlock()
        return bus, col

    def is_available(self) -> bool:
        if is_termux():
            return False
        if not os.environ.get("DBUS_SESSION_BUS_ADDRESS"):
            pass
        try:
            bus, col = self._get_collection()
            locked = col.is_locked()
            bus.close()
            return not locked
        except Exception:
            return False

    def _find_item(self, col, account_name: str):
        items = list(
            col.search_items({"service": SERVICE_NAME, "username": account_name})
        )
        if items:
            return items[0]
        for item in col.get_all_items():
            attrs = item.get_attributes()
            if (
                attrs.get("service") == SERVICE_NAME
                and attrs.get("username") == account_name
            ):
                return item
        return None

    def read_secret(self) -> Optional[str]:
        bus, col = self._get_collection()
        try:
            for account_name in ACCOUNT_NAMES:
                item = self._find_item(col, account_name)
                if item is None:
                    continue
                raw = item.get_secret()
                if not raw:
                    continue
                return raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else str(raw)
            return None
        finally:
            bus.close()

    def write_secret(self, secret: str) -> None:
        target = UNIFIED_ACCOUNT_NAME if is_unified_secret(secret) else ACCOUNT_NAME
        other = ACCOUNT_NAME if target == UNIFIED_ACCOUNT_NAME else UNIFIED_ACCOUNT_NAME
        bus, col = self._get_collection()
        try:
            item = self._find_item(col, target)
            payload = secret.encode("utf-8")
            if item is not None:
                item.set_secret(payload)
            else:
                col.create_item(
                    _secret_label(target),
                    {
                        "service": SERVICE_NAME,
                        "username": target,
                        "xdg:schema": SECRET_SCHEMA,
                    },
                    payload,
                    replace=True,
                )
            other_item = self._find_item(col, other)
            if other_item is not None:
                other_item.delete()
        finally:
            bus.close()

    def delete_secret(self) -> None:
        bus, col = self._get_collection()
        try:
            for account_name in ACCOUNT_NAMES:
                item = self._find_item(col, account_name)
                if item is not None:
                    item.delete()
        finally:
            bus.close()


class DBusSecretBackend(CredentialBackend):

    name = "dbus (Linux Keyring)"

    _SERVICE = "org.freedesktop.secrets"
    _SERVICE_PATH = "/org/freedesktop/secrets"
    _DEFAULT_COL_PATH = "/org/freedesktop/secrets/aliases/default"

    def _open_session(self):
        import dbus

        bus = dbus.SessionBus()
        svc_obj = bus.get_object(self._SERVICE, self._SERVICE_PATH)
        svc = dbus.Interface(svc_obj, "org.freedesktop.Secret.Service")
        _, session_path = svc.OpenSession("plain", dbus.String("", variant_level=1))
        col_path = dbus.ObjectPath(self._DEFAULT_COL_PATH)
        col_obj = bus.get_object(self._SERVICE, col_path)
        col_props = dbus.Interface(col_obj, "org.freedesktop.DBus.Properties")
        if bool(col_props.Get("org.freedesktop.Secret.Collection", "Locked")):
            svc.Unlock([col_path])
        col = dbus.Interface(col_obj, "org.freedesktop.Secret.Collection")
        return dbus, bus, session_path, col, col_props

    def _close_session(self, dbus, bus, session_path) -> None:
        try:
            sess_obj = bus.get_object(self._SERVICE, session_path)
            dbus.Interface(sess_obj, "org.freedesktop.Secret.Session").Close()
        except Exception:
            pass

    def is_available(self) -> bool:
        if is_termux():
            return False
        try:
            dbus, bus, session_path, _, col_props = self._open_session()
            try:
                locked = bool(
                    col_props.Get("org.freedesktop.Secret.Collection", "Locked")
                )
                return not locked
            finally:
                self._close_session(dbus, bus, session_path)
        except Exception:
            return False

    def _find_item_path(self, dbus, bus, col, col_props, account_name: str):
        items = col.SearchItems(
            dbus.Dictionary(
                {"service": SERVICE_NAME, "username": account_name},
                signature="ss",
            )
        )
        if items:
            return items[0]
        for item_path in col_props.Get("org.freedesktop.Secret.Collection", "Items"):
            obj = bus.get_object(self._SERVICE, item_path)
            props = dbus.Interface(obj, "org.freedesktop.DBus.Properties")
            attrs = dict(props.Get("org.freedesktop.Secret.Item", "Attributes"))
            if (
                str(attrs.get("service", "")) == SERVICE_NAME
                and str(attrs.get("username", "")) == account_name
            ):
                return item_path
        return None

    def read_secret(self) -> Optional[str]:
        dbus, bus, session_path, col, col_props = self._open_session()
        try:
            for account_name in ACCOUNT_NAMES:
                item_path = self._find_item_path(dbus, bus, col, col_props, account_name)
                if item_path is None:
                    continue
                item = dbus.Interface(
                    bus.get_object(self._SERVICE, item_path),
                    "org.freedesktop.Secret.Item",
                )
                _, _, val, _ = item.GetSecret(session_path)
                if not val:
                    continue
                return bytes(val).decode("utf-8")
            return None
        finally:
            self._close_session(dbus, bus, session_path)

    def write_secret(self, secret: str) -> None:
        target = UNIFIED_ACCOUNT_NAME if is_unified_secret(secret) else ACCOUNT_NAME
        other = ACCOUNT_NAME if target == UNIFIED_ACCOUNT_NAME else UNIFIED_ACCOUNT_NAME
        dbus, bus, session_path, col, col_props = self._open_session()
        try:
            secret_struct = (
                dbus.ObjectPath(session_path),
                dbus.ByteArray(b""),
                dbus.ByteArray(secret.encode("utf-8")),
                "text/plain",
            )
            item_path = self._find_item_path(dbus, bus, col, col_props, target)
            if item_path is not None:
                item = dbus.Interface(
                    bus.get_object(self._SERVICE, item_path),
                    "org.freedesktop.Secret.Item",
                )
                item.SetSecret(secret_struct)
            else:
                props = dbus.Dictionary(
                    {
                        "org.freedesktop.Secret.Item.Label": dbus.String(
                            _secret_label(target)
                        ),
                        "org.freedesktop.Secret.Item.Attributes": dbus.Dictionary(
                            {
                                "service": SERVICE_NAME,
                                "username": target,
                                "xdg:schema": SECRET_SCHEMA,
                            },
                            signature="ss",
                        ),
                    },
                    signature="sv",
                )
                col.CreateItem(props, secret_struct, dbus.Boolean(True))
            other_path = self._find_item_path(dbus, bus, col, col_props, other)
            if other_path is not None:
                dbus.Interface(
                    bus.get_object(self._SERVICE, other_path),
                    "org.freedesktop.Secret.Item",
                ).Delete()
        finally:
            self._close_session(dbus, bus, session_path)

    def delete_secret(self) -> None:
        dbus, bus, session_path, col, col_props = self._open_session()
        try:
            for account_name in ACCOUNT_NAMES:
                item_path = self._find_item_path(dbus, bus, col, col_props, account_name)
                if item_path is not None:
                    dbus.Interface(
                        bus.get_object(self._SERVICE, item_path),
                        "org.freedesktop.Secret.Item",
                    ).Delete()
        finally:
            self._close_session(dbus, bus, session_path)


class KeyringLibraryBackend(CredentialBackend):

    name = "keyring"

    def is_available(self) -> bool:
        if is_termux():
            return False
        try:
            import keyring

            backend = keyring.get_keyring()
            return "fail" not in type(backend).__name__.lower()
        except Exception:
            return False

    def read_secret(self) -> Optional[str]:
        import keyring

        for account_name in ACCOUNT_NAMES:
            val = keyring.get_password(SERVICE_NAME, account_name)
            if val:
                return val
        return None

    def write_secret(self, secret: str) -> None:
        import keyring

        target = UNIFIED_ACCOUNT_NAME if is_unified_secret(secret) else ACCOUNT_NAME
        other = ACCOUNT_NAME if target == UNIFIED_ACCOUNT_NAME else UNIFIED_ACCOUNT_NAME
        keyring.set_password(SERVICE_NAME, target, secret)
        try:
            keyring.delete_password(SERVICE_NAME, other)
        except Exception:
            pass

    def delete_secret(self) -> None:
        import keyring

        for account_name in ACCOUNT_NAMES:
            try:
                keyring.delete_password(SERVICE_NAME, account_name)
            except Exception:
                pass


class SecretToolBackend(CredentialBackend):

    name = "secret-tool"

    def is_available(self) -> bool:
        return not is_termux() and shutil.which("secret-tool") is not None

    def read_secret(self) -> Optional[str]:
        for account_name in ACCOUNT_NAMES:
            res = subprocess.run(
                ["secret-tool", "lookup", "service", SERVICE_NAME, "username", account_name],
                capture_output=True,
                text=True,
                check=False,
            )
            if res.returncode == 0 and res.stdout:
                return res.stdout
        return None

    def write_secret(self, secret: str) -> None:
        target = UNIFIED_ACCOUNT_NAME if is_unified_secret(secret) else ACCOUNT_NAME
        other = ACCOUNT_NAME if target == UNIFIED_ACCOUNT_NAME else UNIFIED_ACCOUNT_NAME
        res = subprocess.run(
            [
                "secret-tool",
                "store",
                f"--label={_secret_label(target)}",
                "service",
                SERVICE_NAME,
                "username",
                target,
            ],
            input=secret,
            text=True,
            capture_output=True,
            check=False,
        )
        if res.returncode != 0:
            raise RuntimeError(res.stderr.strip() or "secret-tool store failed")
        subprocess.run(
            ["secret-tool", "clear", "service", SERVICE_NAME, "username", other],
            capture_output=True,
            check=False,
        )

    def delete_secret(self) -> None:
        for account_name in ACCOUNT_NAMES:
            subprocess.run(
                ["secret-tool", "clear", "service", SERVICE_NAME, "username", account_name],
                capture_output=True,
                check=False,
            )


class FileFallbackBackend(CredentialBackend):

    name = "file (Termux / Headless)"

    def __init__(self, path: Optional[Path] = None) -> None:
        env_path = os.environ.get("AGM_CRED_FILE")
        self._candidates = [
            Path.home() / ".gemini" / "antigravity-cli" / "antigravity-oauth-token",
            Path.home() / ".gemini" / "antigravity" / "antigravity-oauth-token",
            Path.home() / ".config" / "antigravity" / "credentials",
        ]
        if path is not None:
            self._explicit = True
            self.path = path
        elif env_path:
            self._explicit = True
            self.path = Path(env_path).expanduser()
        else:
            self._explicit = False
            chosen = self._candidates[0]
            for c in self._candidates:
                if c.is_file():
                    chosen = c
                    break
            self.path = chosen

    def is_available(self) -> bool:
        return True

    def read_secret(self) -> Optional[str]:
        paths = [self.path] if self._explicit else [self.path, *self._candidates]
        seen = set()
        for p in paths:
            if p in seen:
                continue
            seen.add(p)
            if not p.is_file():
                continue
            try:
                content = p.read_text(encoding="utf-8").strip()
            except OSError:
                continue
            if content:
                if not self._explicit:
                    self.path = p
                return content
        return None

    def write_secret(self, secret: str) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.path.parent, 0o700)
        except OSError:
            pass
        tmp = self.path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, secret.encode("utf-8"))
        finally:
            os.close(fd)
        os.replace(tmp, self.path)

    def delete_secret(self) -> None:
        paths = [self.path] if self._explicit else [self.path, *self._candidates]
        seen = set()
        for p in paths:
            if p in seen:
                continue
            seen.add(p)
            if p.is_file():
                try:
                    p.unlink()
                except OSError:
                    pass


def get_backend(force: Optional[str] = None) -> CredentialBackend:
    forced = (force or os.environ.get("AGM_BACKEND", "")).strip().lower()
    if forced == "file":
        return FileFallbackBackend()
    if forced == "secretstorage":
        return SecretStorageBackend()
    if forced == "dbus":
        return DBusSecretBackend()
    if forced == "keyring":
        return KeyringLibraryBackend()
    if forced == "secret-tool":
        return SecretToolBackend()

    for backend in (
        SecretStorageBackend(),
        DBusSecretBackend(),
        KeyringLibraryBackend(),
        SecretToolBackend(),
    ):
        if backend.is_available():
            return backend
    return FileFallbackBackend()


def check_and_update() -> tuple[bool, str]:
    repo_dir = Path(__file__).resolve().parent.parent
    if not (repo_dir / ".git").exists():
        return False, "Not a git installation — clone from GitHub to enable updates."
    if not shutil.which("git"):
        return False, "git is not installed."

    fetch = subprocess.run(
        ["git", "-C", str(repo_dir), "fetch", "origin", "main", "--quiet"],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    if fetch.returncode != 0:
        err = (fetch.stderr or "").strip() or "Failed to reach GitHub."
        return False, err

    local = subprocess.run(
        ["git", "-C", str(repo_dir), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=False,
    ).stdout.strip()
    remote = subprocess.run(
        ["git", "-C", str(repo_dir), "rev-parse", "origin/main"],
        capture_output=True,
        text=True,
        check=False,
    ).stdout.strip()

    if not remote or local == remote:
        return False, "Already up to date."

    pull = subprocess.run(
        ["git", "-C", str(repo_dir), "pull", "--ff-only", "origin", "main"],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    if pull.returncode != 0:
        err = (pull.stderr or pull.stdout or "").strip() or "Update failed."
        return False, err

    short_sha = remote[:7]
    return True, f"Updated to latest ({short_sha})"
