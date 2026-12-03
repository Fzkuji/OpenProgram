"""Every web-search backend reads the same in Chinese as in English on Settings > Web search."""
from openprogram.programs.tools.web.web_search import catalog


def test_every_backend_has_its_description_tier_and_steps_in_chinese():
    for provider_id, info in catalog.all_dicts().items():
        assert info["description_zh"] and info["tier_zh"], provider_id
        assert len(info["setup_steps_zh"]) == len(info["setup_steps"]), provider_id
