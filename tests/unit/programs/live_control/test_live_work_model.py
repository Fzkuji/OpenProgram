"""Which model does the work of Live Control."""
import pytest

from openprogram.models.auth.selection import NoUsableCredential
from openprogram.models.auth.types import AuthConfigError
from openprogram.programs.applications.live_control import service


@pytest.fixture
def models(monkeypatch):
    refs = ["openrouter/z", "openai-codex/gpt-6.1-terra", "mine/chat", "other/m"]
    monkeypatch.setattr(service, "_image_models", lambda: [{"id": ref, "name": "Terra" if "terra" in ref else ref} for ref in refs])
    monkeypatch.setattr("openprogram.runtime.conversation.session_settings.session_model.read_session_chat_model",
                        lambda conversation: ("mine", "chat"))
    out: set[str] = set()

    def choose(provider, model, **_):
        if provider in out:
            raise NoUsableCredential("sign in again", provider_id=provider, rows=[])
        if provider == "other":
            raise AuthConfigError("no credentials", provider_id=provider)
    monkeypatch.setattr("openprogram.models.auth.selection.choose", choose)
    monkeypatch.setattr("openprogram.models.providers.catalog.metadata.is_configured", lambda provider: False)
    return out


def test_the_conversations_model_does_the_work_and_another_only_where_it_cannot(models):
    assert service.work_model("chat_1") == "mine/chat" and service.stand_in("mine/chat", "chat_1") == ""
    models.add("mine")  # Its sign-in is over.
    assert service.work_model("chat_1") == "openai-codex/gpt-6.1-terra"
    assert service.stand_in("openai-codex/gpt-6.1-terra", "chat_1") == "Terra"
    assert service.work_model("chat_1", ("openai-codex/gpt-6.1-terra",)) == "openrouter/z"
    models.update(("openai-codex", "openrouter"))
    assert service.work_model("chat_1") == ""
