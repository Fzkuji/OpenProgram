"""The app shell's CSP: same-origin scripts only, no eval, WebAssembly and
blob workers allowed for the 3D and Gaussian-splat viewers."""

from openprogram.interfaces.server.owner_auth import _shell_content_security_policy


def _directives(policy: bytes) -> dict[str, list[str]]:
    out = {}
    for part in policy.decode("ascii").split(";"):
        words = part.split()
        if words:
            out[words[0]] = words[1:]
    return out


def test_scripts_stay_same_origin_and_eval_stays_off():
    directives = _directives(_shell_content_security_policy())
    script = directives["script-src"]
    assert script[0] == "'self'"
    assert "'unsafe-eval'" not in script and "'unsafe-inline'" not in script
    assert "'wasm-unsafe-eval'" in script
    assert "blob:" not in script and "*" not in script
    assert directives["object-src"] == ["'none'"]
    assert directives["frame-ancestors"] == ["'none'"]


def test_workers_may_start_from_blobs_the_page_made():
    assert _directives(_shell_content_security_policy())["worker-src"] == ["'self'", "blob:"]


def test_inline_scripts_are_allowed_by_hash_only():
    body = b"<html><script>console.log(1)</script><script src=/a.js></script></html>"
    script = _directives(_shell_content_security_policy(body))["script-src"]
    assert len([s for s in script if s.startswith("'sha256-")]) == 1
