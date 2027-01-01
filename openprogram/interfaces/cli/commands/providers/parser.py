"""Argument parser for the ``openprogram providers`` verbs."""
from __future__ import annotations

import argparse


def build_parser(sub: argparse._SubParsersAction) -> None:
    """Register credential-management verbs directly on the parent.

    Per docs/design/cli/naming.md, commands have the shape
    ``<noun> [<noun> ...] <verb>``. This function is called with the
    ``providers`` subparser as its parent, so the verbs land as
    ``providers login``, ``providers list``, etc. ``keys`` is the only
    nested noun (``providers keys <provider> list`` / ``add`` / ...).

    Expected use from :func:`openprogram.interfaces.cli.application.main`::

        p_providers = sub.add_parser("providers", ...)
        providers_sub = p_providers.add_subparsers(dest="providers_cmd")
        from openprogram.interfaces.cli.commands.providers import build_parser
        build_parser(providers_sub)
    """
    auth_sub = sub

    # keys — a provider's ordered list of keys and sign-ins
    build_keys_parser(auth_sub)

    # login — the same as `keys <provider> add`
    p_login = auth_sub.add_parser(
        "login", help="Add a key or sign in to a provider (same as `keys PROVIDER add`)")
    p_login.add_argument("provider", help="Provider id (e.g. openai-codex, anthropic)")
    add_key_arguments(p_login)

    # list
    p_list = auth_sub.add_parser("list", help="List every provider's keys and sign-ins")
    p_list.add_argument("--json", action="store_true", help="Output JSON")

    # available — browse/search the full provider catalogue
    p_avail = auth_sub.add_parser(
        "available",
        aliases=["search", "catalog"],
        help="List every LLM provider you can configure (the full "
             "catalogue, incl. community ones); optional QUERY filters it.",
        description=(
            "Show all providers OpenProgram knows about — the built-in "
            "ones plus the community catalogue (models.dev). This is the "
            "list you pick an id from for `openprogram providers login "
            "<id>`. Pass a QUERY to filter by id or label (case-"
            "insensitive substring), e.g. `providers available minimax`."
        ),
    )
    p_avail.add_argument(
        "query", nargs="?", default=None,
        help="Filter to providers whose id or label contains this text.",
    )
    p_avail.add_argument(
        "--json", action="store_true",
        help="Output JSON (for scripts / agents).")
    p_avail.add_argument(
        "--configured", action="store_true",
        help="Only show providers that already have a key / credential.")

    # discover
    p_disc = auth_sub.add_parser("discover", help="Scan external sources")
    p_disc.add_argument("--json", action="store_true", help="Output JSON")

    # adopt
    p_adopt = auth_sub.add_parser("adopt",
        help="Adopt a discovered credential into the store")
    p_adopt.add_argument("source_id", nargs="?", default=None,
        help="Source id from `discover` output (codex_cli, qwen_cli, gh_cli). "
             "Omit when using --all.")
    p_adopt.add_argument("--all", dest="adopt_all", action="store_true",
                         help="Adopt every sign-in discover finds; ones already added are skipped")

    # logout
    p_logout = auth_sub.add_parser("logout", help="Remove every stored key and sign-in of a provider")
    p_logout.add_argument("provider", help="Provider id to log out of")
    p_logout.add_argument("--yes", action="store_true", help="Skip confirmation")

    # status
    p_status = auth_sub.add_parser(
        "status",
        help="Every connected provider's health, quota and 30-day spend; "
             "with PROVIDER, that provider's keys and sign-ins",
    )
    p_status.add_argument("provider", nargs="?", default=None,
                          help="Provider id to show one provider (omit for every provider)")
    p_status.add_argument("--refresh", action="store_true",
                          help="Read each provider's quota endpoint now instead of using values "
                               "under ten minutes old")
    p_status.add_argument("--json", action="store_true",
                          help="Output the same JSON as GET /api/providers/status")

    # doctor — diagnostic report over every pool
    p_doctor = auth_sub.add_parser(
        "doctor", help="Diagnose credentials (expiry, refresh, cooldown, conflicts)",
    )
    p_doctor.add_argument("--json", action="store_true", help="Output JSON")

    # setup — interactive wizard that chains discover → login → status
    auth_sub.add_parser(
        "setup", help="Interactive first-time setup",
    )

    # aliases — show the short-name → canonical table
    p_aliases = auth_sub.add_parser(
        "aliases", help="List provider short-name aliases",
    )
    p_aliases.add_argument("--json", action="store_true", help="Output JSON")

    # local-server — start a local provider's server when a call needs it
    p_local = auth_sub.add_parser(
        "local-server",
        help="Show or set whether a local provider's server starts when a call needs it",
        description="With autostart on, a call to this local provider whose server is not "
                    "running starts it with the start command first. Off by default.")
    p_local.add_argument("provider", help="Local provider id (ollama, lmstudio, vllm, llamacpp, local, "
                                          "or a custom local provider)")
    p_local.add_argument("--autostart", choices=["on", "off"], default=None,
                         help="Start the server on demand (on) or never (off)")
    p_local.add_argument("--command", default=None, dest="server_command", metavar="CMD",
                         help="The command that starts the server, e.g. \"vllm serve Qwen/Qwen3-8B\"; "
                              "an empty string goes back to the default")

    # add-custom — add a custom OpenAI- or Anthropic-compatible provider
    p_custom = auth_sub.add_parser(
        "add-custom",
        help="Add a custom OpenAI- or Anthropic-compatible provider (local or remote)",
    )
    p_custom.add_argument("name", help="Display name (e.g. \"MLX Server\")")
    p_custom.add_argument("--base-url", required=True, dest="base_url",
                          help="Endpoint base URL (e.g. http://127.0.0.1:8080/v1)")
    p_custom.add_argument("--id", default="", dest="provider_id",
                          help="Optional kebab-case provider id (derived from name when omitted)")
    p_custom.add_argument("--local", action="store_true",
                          help="Mark as a local server (API key optional)")
    p_custom.add_argument("--api", choices=["openai-completions", "anthropic-messages"],
                          default="openai-completions",
                          help="Wire protocol (default: openai-completions)")
    p_custom.add_argument("--json", action="store_true", help="Output JSON")

    # config — show or set a provider's base URL and settings
    p_cfg = auth_sub.add_parser(
        "config",
        help="Show or update a provider's endpoint base URL and non-secret settings",
    )
    p_cfg.add_argument("provider", help="Provider id (e.g. ollama, lmstudio, custom id)")
    p_cfg.add_argument("--base-url", default=None, dest="base_url",
                       help="Set or override the provider API base URL")
    p_cfg.add_argument("--clear-base-url", action="store_true", dest="clear_base_url",
                       help="Clear a saved base URL override and return to the default")
    p_cfg.add_argument("--json", action="store_true", help="Output JSON")


# Built here, not beside the handlers in ``keys.py``: every command builds
# the whole parser, and the handlers import the provider catalog.
def add_key_arguments(p: argparse.ArgumentParser) -> None:
    """The options ``keys <p> add`` and ``login <p>`` share."""
    p.add_argument("--name", default=None, help="A name to tell this key or sign-in apart")
    p.add_argument("--method", default=None,
                   help="Way to connect (api_key, pkce_oauth, device_code, import_from_cli, "
                        "paste_token); omit it to use the recommended one")
    p.add_argument("--api-key", default=None, dest="api_key",
                   help="The API key, without a prompt. It stays in shell history; "
                        "prefer --api-key-stdin")
    p.add_argument("--api-key-stdin", action="store_true", dest="api_key_stdin",
                   help="Read the API key from stdin, e.g. "
                        "`printf %%s \"$KEY\" | openprogram providers keys deepseek add --api-key-stdin`; "
                        "in PowerShell `$env:KEY | openprogram providers keys deepseek add --api-key-stdin`")
    p.add_argument("--no-check", action="store_true", dest="no_check",
                   help="Save the key without checking it with the provider first")


def build_keys_parser(sub: argparse._SubParsersAction) -> None:
    p_keys = sub.add_parser(
        "keys", help="List and manage a provider's keys and sign-ins",
        description="A provider's keys and sign-ins form one ordered list. Name one by its "
                    "name, its id, or its number in `list`.")
    p_keys.add_argument("provider", help="Provider id (e.g. openai, anthropic, openai-codex)")
    ks = p_keys.add_subparsers(dest="keys_cmd", metavar="verb")

    p_list = ks.add_parser("list", help="Show the provider's keys and sign-ins in order")
    p_list.add_argument("--json", action="store_true", help="Output the same JSON as the web API")

    add_key_arguments(ks.add_parser("add", help="Add a key or sign in"))

    p_rep = ks.add_parser("replace", help="Put a new key in a stored key's place")
    p_rep.add_argument("name", help="The key's name, id or number")
    p_rep.add_argument("--api-key", default=None, dest="api_key",
                       help="The new key, without a prompt; prefer --api-key-stdin")
    p_rep.add_argument("--api-key-stdin", action="store_true", dest="api_key_stdin",
                       help="Read the new key from stdin")

    p_ren = ks.add_parser("rename", help="Give a key or sign-in another name")
    p_ren.add_argument("name", help="The key's name, id or number")
    p_ren.add_argument("new_name", help="The new name (empty to show the account or key ending)")

    p_mv = ks.add_parser("move", help="Change where a key sits in the order")
    p_mv.add_argument("name", help="The key's name, id or number")
    where = p_mv.add_mutually_exclusive_group(required=True)
    where.add_argument("--up", action="store_true", help="One place earlier")
    where.add_argument("--down", action="store_true", help="One place later")
    where.add_argument("--to", type=int, default=None, metavar="N", help="To place N (1 is first)")

    for verb, text in (("enable", "Use this key again"), ("disable", "Stop using this key, keeping it")):
        ks.add_parser(verb, help=text).add_argument("name", help="The key's name, id or number")

    p_chk = ks.add_parser("check", help="Check keys with the provider now")
    p_chk.add_argument("name", nargs="?", default=None, help="The key to check (omit for all)")

    p_rm = ks.add_parser("remove", help="Remove a key or sign-in")
    p_rm.add_argument("name", help="The key's name, id or number")
    p_rm.add_argument("--yes", action="store_true", help="Remove without asking")

    p_st = ks.add_parser("strategy", help="Set how the keys take turns")
    p_st.add_argument("strategy", choices=["in-order", "evenly", "least-used"],
                      help="in-order: the first usable one; evenly: each in turn; "
                           "least-used: the one used least")
