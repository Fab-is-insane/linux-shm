from lshm.collectors.apps import AppGroup, ProcInfo
from lshm.collectors.security import ListeningPort, SecuritySnapshot, SshSummary
from lshm.views import apps_view, moment_lines, port_summary, procs_view


def p(pid, name, user="alice", cpu=0.0, rss=0, app="app:x", cmd=None):
    return ProcInfo(pid, 1, name, user, cmd or name, cpu, rss, 0, 0, 0, "S", app)


def g(name, kind="app", cpu=0.0, mem=0, users=("alice",)):
    return AppGroup(f"{kind}:{name}", kind, name, cpu=cpu, mem=mem, users=set(users))


def test_apps_view_sorts_and_filters():
    groups = [g("firefox", cpu=5, mem=3), g("postgres", "service", cpu=20, mem=1, users=("postgres",)),
              g("Blender", cpu=1, mem=9)]
    assert [x.name for x in apps_view(groups, "cpu")] == ["postgres", "firefox", "Blender"]
    assert [x.name for x in apps_view(groups, "mem")] == ["Blender", "firefox", "postgres"]
    assert [x.name for x in apps_view(groups, "name")] == ["Blender", "firefox", "postgres"]
    assert [x.name for x in apps_view(groups, "cpu", "SERVICE")] == ["postgres"]  # kind matches
    assert [x.name for x in apps_view(groups, "cpu", "postg")] == ["postgres"]  # user or name


def test_procs_view_scopes_to_one_app():
    procs = [p(1, "firefox", cpu=3, app="app:firefox"), p(2, "Web Content", cpu=9, app="app:firefox"),
             p(3, "bash", cpu=50, app="process:bash", cmd="bash -c make")]
    assert [x.pid for x in procs_view(procs, "cpu", only_app="app:firefox")] == [2, 1]
    assert [x.pid for x in procs_view(procs, "cpu", "make")] == [3]  # matches the command line
    assert len(procs_view(procs, limit=2)) == 2


def test_port_summary():
    ports = [ListeningPort("tcp", "0.0.0.0", 22, 1, "sshd", "all interfaces", is_new=True),
             ListeningPort("tcp", "127.0.0.1", 631, 2, "cupsd", "local"),
             ListeningPort("udp", "0.0.0.0", 50000, 3, "chrome", "all interfaces", transient=True)]
    s = port_summary(SecuritySnapshot(0, ports, SshSummary(), [], []))
    assert (s.listening, s.exposed, s.new, s.hidden) == (2, 1, 1, 1)


def test_moment_lines():
    bucket = {"cpu": 40.2, "cpu_max": 91.0, "mem": 55.0, "swap": None, "load1": 1.5, "disk_r": 2048,
              "disk_w": None, "net_rx": 0, "net_tx": 1024, "psi_cpu": None, "psi_mem": None, "psi_io": None}
    usage, io, stalls = moment_lines(bucket)
    assert usage.startswith("CPU 40% (peak 91%)") and "swap 0%" in usage
    assert "↓2.0K/s" in io and stalls is None
