import pytest

from lshm.collectors.apps import ProcInfo, cgroup_path, classify_cgroup, group_memory


@pytest.mark.parametrize(
    "path,expected",
    [
        ("/system.slice/nginx.service", ("service", "nginx")),
        ("/system.slice/system-getty.slice/getty@tty1.service", ("service", "getty")),
        ("/system.slice/systemd-journald.service", ("service", "systemd-journald")),
        ("/user.slice/user-1000.slice/user@1000.service/app.slice/app-gnome-firefox-4211.scope", ("app", "firefox")),
        ("/user.slice/user-1000.slice/user@1000.service/app.slice/app-gnome-org.gnome.Nautilus-2310.scope",
         ("app", "Nautilus")),
        ("/user.slice/user-1000.slice/user@1000.service/app.slice/app-org.kde.konsole-81723.scope",
         ("app", "konsole")),
        ("/user.slice/user-1000.slice/user@1000.service/app.slice/app-gnome-code-8812.scope", ("app", "code")),
        ("/user.slice/user-1000.slice/user@1000.service/app.slice/app-gnome-google\\x2dchrome-1234.scope",
         ("app", "google-chrome")),
        ("/user.slice/user-1000.slice/user@1000.service/app.slice/"
         "app-gnome-firefox_firefox-5d4c3b2a-1111-2222-3333-444455556666.scope", ("app", "firefox")),
        ("/user.slice/user-1000.slice/user@1000.service/app.slice/app-flatpak-org.gimp.GIMP-881.scope",
         ("flatpak", "GIMP")),
        ("/user.slice/user-1000.slice/user@1000.service/app.slice/"
         "snap.spotify.spotify-5d4c3b2a-1111-2222-3333-444455556666.scope", ("snap", "spotify")),
        ("/system.slice/snap.lxd.daemon.service", ("snap", "lxd")),
        ("/user.slice/user-1000.slice/user@1000.service/app.slice/app-pipewire@autostart.service", ("app", "pipewire")),
        ("/user.slice/user-1000.slice/user@1000.service/session.slice/pipewire.service", ("service", "pipewire")),
        ("/system.slice/docker-3f2a9b8c7d6e5f4a3b2c1d0e9f8a7b6c5d4e3f2a1b0c9d8e7f6a5b4c3d2e1f0a.scope",
         ("container", "docker 3f2a9b8c7d6e")),
        ("/machine.slice/libpod-0123456789abcdef0123456789abcdef.scope", ("container", "podman 0123456789ab")),
        ("/kubepods.slice/kubepods-burstable.slice/kubepods-burstable-pod1.slice/"
         "cri-containerd-abcdefabcdef0123456789.scope", ("container", "k8s abcdefabcdef")),
        ("/docker/3f2a9b8c7d6e5f4a3b2c1d0e9f8a", ("container", "docker 3f2a9b8c7d6e")),
        ("/lxc.payload.web01/system.slice/nginx.service", ("container", "lxc web01")),
        ("/init.scope", ("system", "systemd")),
        ("/user.slice/user-1000.slice/user@1000.service/init.scope", ("system", "systemd")),
        ("/user.slice/user-1000.slice/user@1000.service", ("system", "systemd --user")),
        # Shells / terminals / ssh sessions: fall back to grouping by executable.
        ("/user.slice/user-1000.slice/session-3.scope", None),
        ("/user.slice/user-1000.slice/user@1000.service/app.slice/vte-spawn-0a1b2c3d.scope", None),
        ("/user.slice/user-1000.slice/user@1000.service/tmux-spawn-0a1b2c3d.scope", None),
        ("/", None),
        (None, None),
    ],
)
def test_classify_cgroup(path, expected):
    assert classify_cgroup(path) == expected


def test_cgroup_path_v2():
    assert cgroup_path("0::/system.slice/cron.service\n") == "/system.slice/cron.service"


def test_cgroup_path_v1_hybrid():
    text = (
        "12:pids:/system.slice/cron.service\n"
        "11:memory:/system.slice/cron.service\n"
        "1:name=systemd:/system.slice/cron.service\n"
        "0::/system.slice/cron.service\n"
    )
    assert cgroup_path(text) == "/system.slice/cron.service"
    v1_only = "12:pids:/user.slice\n1:name=systemd:/system.slice/ssh.service\n"
    assert cgroup_path(v1_only) == "/system.slice/ssh.service"


def _p(rss, shared):
    return ProcInfo(1, 0, "x", "u", "x", 0, rss, shared, 0, 0, "running", "k")


def test_group_memory_counts_shared_once():
    # three processes each mapping the same 100 MB of shared libraries
    procs = [_p(150, 100), _p(130, 100), _p(120, 100)]
    assert group_memory(procs) == 50 + 30 + 20 + 100
    assert group_memory([]) == 0


@pytest.mark.parametrize(
    "name,exe,expected",
    [
        ("gnome-terminal-", "/usr/libexec/gnome-terminal-server", "gnome-terminal-server"),  # comm truncated
        ("python3", "/usr/bin/python3.13", "python3.13"),
        ("claude", "/home/u/.local/share/claude/versions/2.1.285", "claude"),  # versioned binary
        ("bash", "", "bash"),
        ("?", "/usr/bin/foo", "foo"),
        ("chrome.exe", "C:\\chrome.exe", "chrome"),
    ],
)
def test_process_label(name, exe, expected):
    from lshm.collectors.apps import process_label

    assert process_label(name, exe.replace("\\", "/")) == expected
