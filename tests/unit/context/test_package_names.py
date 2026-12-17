"""``openprogram.runtime.context`` gives each of its names on first use."""
from __future__ import annotations

import importlib

import pytest

import openprogram.runtime.context as context


@pytest.mark.parametrize("name", context.__all__)
def test_each_name_is_its_modules_own(name):
    module = importlib.import_module(f"openprogram.runtime.context.{context._EXPORTS[name]}")
    expected = module.default_tracker if name == "usage_tracker" else getattr(module, name)
    assert getattr(context, name) is expected


def test_the_listed_names_are_the_ones_it_gives():
    assert sorted(context.__all__) == sorted(context._EXPORTS)


def test_an_unknown_name_is_an_attribute_error():
    with pytest.raises(AttributeError, match="no attribute 'nothing'"):
        context.nothing


def test_a_module_of_the_package_still_imports_by_name():
    from openprogram.runtime.context import session_database
    assert session_database is importlib.import_module("openprogram.runtime.context.session_database")
