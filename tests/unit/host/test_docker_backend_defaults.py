from openprogram.host.backend import backend_for
from openprogram.host.backend.docker import DockerBackend
from openprogram.host.machines import Connection, Machine


def test_a_docker_machine_with_no_limits_set_starts():
    """An unset limit reads as empty from a connection; the backend takes it as no limit."""
    b = backend_for(Machine("box", "box", Connection("docker", {})), "sess/1")
    assert isinstance(b, DockerBackend) and b.memory_mb is None and b.cpus is None and b.tmpfs_mb is None
