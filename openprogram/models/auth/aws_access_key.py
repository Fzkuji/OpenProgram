"""The AWS access key Amazon Bedrock signs with, read locally.

From the environment, or a profile's own entries in the AWS config and
credentials files; each keeps its own session token, as magpie's
``KeepSecrets`` keeps a token with its own access key (yetone/magpie
``internal/provider/keep_secrets.go``, MIT License). An SSO, role or
``credential_process`` profile holds no key and is refused: AWS's resolvers
for those make their own network calls (STS, SSO, instance metadata) outside
OpenProgram's managed transport. Signing is ``models/providers/shared/bedrock_auth.py``'s.
"""
from __future__ import annotations

import os


class NoAccessKey(RuntimeError):
    """No access key to sign a Bedrock request with."""


def region() -> str:
    """The region a Bedrock client is made for: the environment's, else us-east-1."""
    return os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION") or "us-east-1"


def access_key(profile: str = "") -> dict[str, str]:
    """The access key to sign with, as boto3 client keywords. A named
    ``profile`` is read from the AWS config and credentials files; without
    one, the environment's key, else the files' profile (``AWS_PROFILE`` or
    ``default``). Each keeps its own session token. :class:`NoAccessKey`
    when none holds a key."""
    if os.environ.get("AWS_BEDROCK_SKIP_AUTH") == "1":
        return {"aws_access_key_id": "dummy-access-key", "aws_secret_access_key": "dummy-secret-key"}
    found: dict[str, str] = {}
    if not profile:
        found = {"aws_access_key_id": os.environ.get("AWS_ACCESS_KEY_ID", ""),
                 "aws_secret_access_key": os.environ.get("AWS_SECRET_ACCESS_KEY", ""),
                 "aws_session_token": os.environ.get("AWS_SESSION_TOKEN", "")}
    if not (found.get("aws_access_key_id") and found.get("aws_secret_access_key")):
        try:
            import botocore.exceptions
            import botocore.session
        except ImportError as exc:
            raise NoAccessKey("the optional AWS SDK is not installed") from exc
        try:
            scoped = botocore.session.Session(profile=profile or None).get_scoped_config()
        except botocore.exceptions.ProfileNotFound as exc:
            raise NoAccessKey(f"no AWS profile {profile or os.environ.get('AWS_PROFILE', '')!r}") from exc
        found = {k: str(scoped.get(k) or "") for k in
                 ("aws_access_key_id", "aws_secret_access_key", "aws_session_token")}
    if not (found["aws_access_key_id"] and found["aws_secret_access_key"]):
        raise NoAccessKey("Bedrock takes a Bedrock API key or an AWS access key: add the key, set "
                          "AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY, or name a profile that holds them "
                          "(an SSO, role or credential_process profile is not read)")
    return {k: v for k, v in found.items() if v}


def has_access_key(profile: str = "") -> bool:
    """Whether :func:`access_key` finds a key, read locally."""
    try:
        access_key(profile)
    except NoAccessKey:
        return False
    return True


__all__ = ["NoAccessKey", "access_key", "has_access_key", "region"]
