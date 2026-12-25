"""Every setting is either common to a person's computers or belongs to each one."""
from __future__ import annotations

from openprogram.operations.own_computers import items
from openprogram.state.settings import SETTINGS


def test_every_setting_is_named_by_one_of_the_two_lists():
    unnamed = [spec.key for spec in SETTINGS if items.is_shared_setting(spec.key) is None]
    assert not unnamed, f"add them to SHARED_SETTINGS or OWN_SETTINGS in operations/own_computers/items.py: {unnamed}"


def test_what_describes_or_protects_one_computer_stays_on_it():
    for key in ("ui.web_port", "sandbox.mode", "own_computers.give_keys", "shell.windows_bash_path", "update.channel",
                "computer_use.whole_screen", "storage.warn_free_gb"):
        assert items.is_shared_setting(key) is False, key
    for key in ("agent.max_hops", "memory.core.inject", "interface.view"):
        assert items.is_shared_setting(key) is True, key


def test_every_reason_is_said_in_both_languages():
    assert all(english and any("\u4e00" <= letter <= "\u9fff" for letter in chinese) for english, chinese in items.REASONS.values())
