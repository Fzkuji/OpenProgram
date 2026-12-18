"""Git-Forge and Issue-Tracker connectors (GitHub App, GitLab, Linear)."""

# Each name loads its module on first use: the GitHub App client loads cryptography, which the forge routes need only to sign.
_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    "MAX_FORGE_LOG_BYTES": ("common", "MAX_FORGE_LOG_BYTES"),
    "MAX_FORGE_RESPONSE_BYTES": ("common", "MAX_FORGE_RESPONSE_BYTES"),
    "forge_http_request": ("common", "forge_http_request"),
    "is_repo_allowed": ("common", "is_repo_allowed"),
    "resolve_installation_secret": ("common", "resolve_installation_secret"),
    "scrub_forge_text": ("common", "scrub_forge_text"),
    "strip_preview_url_secrets": ("common", "strip_preview_url_secrets"),
    "commit_workspace_changes": ("git_ops", "commit_workspace_changes"),
    "derive_https_clone_url": ("git_ops", "derive_https_clone_url"),
    "ephemeral_git_clone": ("git_ops", "ephemeral_git_clone"),
    "ephemeral_git_push": ("git_ops", "ephemeral_git_push"),
    "validate_git_ref": ("git_ops", "validate_git_ref"),
    "GitHubAppClient": ("github_app", "GitHubAppClient"),
    "mint_github_app_jwt": ("github_app", "mint_github_app_jwt"),
    "GitLabClient": ("gitlab", "GitLabClient"),
    "LinearClient": ("linear", "LinearClient"),
}


def __getattr__(name: str):
    target = _LAZY_EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    from importlib import import_module

    value = getattr(import_module(f".{target[0]}", __name__), target[1])
    globals()[name] = value
    return value

__all__ = [
    "GitHubAppClient",
    "GitLabClient",
    "LinearClient",
    "MAX_FORGE_LOG_BYTES",
    "MAX_FORGE_RESPONSE_BYTES",
    "commit_workspace_changes",
    "derive_https_clone_url",
    "ephemeral_git_clone",
    "ephemeral_git_push",
    "forge_http_request",
    "is_repo_allowed",
    "mint_github_app_jwt",
    "resolve_installation_secret",
    "scrub_forge_text",
    "strip_preview_url_secrets",
    "validate_git_ref",
]
