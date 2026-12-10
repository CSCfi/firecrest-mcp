"""Token authentication: the FirecREST token, read from a file on every request."""

import sys
import time
from pathlib import Path

import jwt

from firecrest_mcp import settings


def check_private_windows(path: Path) -> None:
    """Refuse the file if its ACL grants access to anyone but the user, SYSTEM and
    Administrators (the rule of OpenSSH for Windows). Windows has no mode bits."""
    if sys.platform != "win32":
        raise NotImplementedError
    import ntsecuritycon
    import win32api
    import win32security

    path.stat()  # A missing file raises OSError, like on other systems.
    process = win32security.OpenProcessToken(
        win32api.GetCurrentProcess(), ntsecuritycon.TOKEN_QUERY
    )
    user = win32security.GetTokenInformation(process, win32security.TokenUser)[0]
    trusted = {win32security.ConvertSidToStringSid(user), "S-1-5-18", "S-1-5-32-544"}
    dacl = win32security.GetFileSecurity(
        str(path), win32security.DACL_SECURITY_INFORMATION
    ).GetSecurityDescriptorDacl()
    # A null DACL grants everyone access. Each ACE is ((type, flags), mask, sid).
    if dacl is None or any(
        ace[0][0] == ntsecuritycon.ACCESS_ALLOWED_ACE_TYPE
        and win32security.ConvertSidToStringSid(ace[-1]) not in trusted
        for ace in map(dacl.GetAce, range(dacl.GetAceCount()))
    ):
        grant = f'"{win32api.GetUserName()}:F"'
        raise RuntimeError(
            f"Token file {path} is accessible by other users. Run "
            f'`icacls "{path}" /inheritance:r /grant:r {grant}` to fix this.'
        )


class TokenAuth:
    def _is_unexpired_jwt(self, token: str) -> bool:
        try:
            # Only the expiry is read here. FirecREST verifies the signature, and the
            # client has no key.
            payload = jwt.decode(
                token,
                options={
                    "verify_signature": False,
                    "verify_exp": False,
                    "verify_aud": False,
                },
            )
            return time.time() <= payload["exp"]
        except (jwt.PyJWTError, KeyError, TypeError):
            return False

    def get_access_token(self):
        path = settings.token_file
        try:
            # Refuse the file if group or others have any permission bits set
            # (same rule as SSH private keys).
            if sys.platform == "win32":
                check_private_windows(path)
            elif path.stat().st_mode & 0o077:
                raise RuntimeError(
                    f"Token file {path} is accessible by other users. "
                    f"Run `chmod 600 {path}` to fix this."
                )
            token = path.read_text().strip()
        except OSError as e:
            raise RuntimeError(f"Could not read token file {path}: {e}") from e
        if not token:
            raise RuntimeError(f"Token file {path} is empty.")
        if not self._is_unexpired_jwt(token):
            raise RuntimeError(
                f"Token file {path} holds a token that is invalid or has expired. "
                "Write a new token to it."
            )
        return token
