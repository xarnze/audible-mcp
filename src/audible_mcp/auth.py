import fcntl
import hashlib
import json
import os
import stat
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from getpass import getpass
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from audible import Authenticator


class OperationError(Exception):
    """Operational failure with a safe, fixed error code."""


@contextmanager
def lease(path: Path, *, shared: bool = False, blocking: bool = False) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        mode = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
        try:
            fcntl.flock(fd, mode if blocking else mode | fcntl.LOCK_NB)
        except BlockingIOError:
            raise OperationError("operation_in_progress") from None
        yield
    finally:
        os.close(fd)


def load_auth(path: Path, marketplace: str) -> Authenticator:
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise OperationError("insecure_auth_file")
        auth = Authenticator.from_file(path)
        if auth.locale is None or auth.locale.country_code != marketplace:
            raise OperationError("auth_marketplace_mismatch")
        if "signing" not in auth.available_auth_modes:
            raise OperationError("invalid_auth_state")
        account_key(auth)
        return auth
    except FileNotFoundError:
        raise OperationError("auth_missing") from None
    except OperationError:
        raise
    except Exception:
        raise OperationError("invalid_auth_state") from None


def fsync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def save_auth(path: Path, auth: Authenticator) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, temporary = tempfile.mkstemp(prefix=".audible-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(auth.to_dict(), stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        fsync_directory(path.parent)
    finally:
        Path(temporary).unlink(missing_ok=True)


def account_key(auth: Authenticator) -> str:
    user_id = (auth.customer_info or {}).get("user_id")
    if not isinstance(user_id, str) or not user_id:
        raise OperationError("auth_missing_account_identity")
    return hashlib.sha256(user_id.encode()).hexdigest()


def external_browser(url: str) -> str:
    expected = urlsplit(parse_qs(urlsplit(url).query)["openid.return_to"][0])
    print(f"Open this Amazon sign-in URL in your browser:\n\n{url}\n")
    print("Sign in and complete any challenges. Copy the final address, even on an error page.")
    if not os.isatty(0):
        raise OperationError("interactive_terminal_required")
    while True:
        address = getpass("Paste the final Amazon URL (hidden): ").strip()
        try:
            result = urlsplit(address)
            if (result.scheme, result.netloc, result.path) == (
                expected.scheme,
                expected.netloc,
                expected.path,
            ) and parse_qs(result.query).get("openid.oa2.authorization_code"):
                return address
        except ValueError:
            pass
        print("Expected the final Amazon maplanding URL with an authorization code.")
