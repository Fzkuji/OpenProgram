"""Names of files that hold keys and passwords.

A folder of a knowledge collection is searched without them, and a
conversation that works in the home folder shows and sends none of them.
"""
from __future__ import annotations

import re

_SECRET_NAME = re.compile(
    # .env, .env.local and prod.env, but not a template without values
    r".*\.env(\.(?!example|sample|template|dist).*)?"
    r"|id_(rsa|dsa|ecdsa|ed25519)(_sk)?(\.pub)?"
    r"|.*\.(pem|key|p12|pfx|jks|keystore|kdbx|gpg|ppk|ovpn)"
    r"|(credentials?|secrets?|tokens?|passwords?)(\.[a-z0-9]+)?"
    r"|.*[-_.](credentials?|secrets?)\.(json|ya?ml|toml|ini|cfg|conf|properties|txt)"
    r"|(client[-_]?secret|service[-_]?account).*\.json|auth\.json|(.*\.)?kubeconfig(\.ya?ml)?"
    r"|\.git-credentials|\.htpasswd|[._]netrc|\.npmrc|\.pypirc|\.pgpass",
    re.IGNORECASE,
)


def is_secret_name(name: str) -> bool:
    """Whether ``name``, without its folder, is one that files with keys or passwords have."""
    return bool(_SECRET_NAME.fullmatch(name))


__all__ = ["is_secret_name"]
