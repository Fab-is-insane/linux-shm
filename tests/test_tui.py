"""Headless smoke tests for the Textual UI."""

import math
import time

import pytest

from lshm.config import Config
from lshm.store import AppRow, Store
from lshm.tui.app import AppsView, HistoryChart, LshmApp


def seeded_store(path) -> Store:
    store = Store(path)
    now = time.time()
    for i in range(720):  # 2h of samples every 10s
        ts = now - 7200 + i * 10
        cpu = 20 + 15 * math.sin(i / 40) + (60 if 300 < i < 330 else 0)
        store.add_sample(ts, {"cpu": cpu, "mem": 45 + i / 40, "swap": 2, "load1": 0.5,
                              "disk_r": 1e5, "disk_w": 4e5 if i % 50 == 0 else 1e4,
                              "net_rx": 2e4, "net_tx": 5e3})
        if i % 3 == 0:
            store.add_app_samples(ts, [
                AppRow("app:firefox", "firefox", cpu * 0.6, 2_500_000_000, 0, 1e4, 30),
                AppRow("service:postgresql", "postgresql", 3.0, 400_000_000, 1e5, 2e5, 8),
            ])
    store.add_event(now - 7200 + 300 * 10, "resource", "crit", "CPU critical: 95%", "Top: firefox 57%")
    store.add_event(now - 1800, "ssh", "warn", "14 failed SSH logins from 203.0.113.9", "Users tried: root")
    return store


@pytest.fixture
def app(tmp_path):
    cfg = Config()
    cfg.security_interval = 3600
    store = seeded_store(tmp_path / "h.db")
    yield LshmApp(cfg, store, record=True)
    store.close()


async def test_all_tabs_render(app):
    async with app.run_test(size=(140, 45)) as pilot:
        await pilot.pause(2.5)  # let the first collection + security scan land
        for key in ("2", "3", "4", "1"):
            await pilot.press(key)
            await pilot.pause(0.3)
        assert app.query_one("#insights").data is not None


async def test_apps_drilldown_and_back(app):
    async with app.run_test(size=(140, 45)) as pilot:
        await pilot.pause(2.5)
        await pilot.press("2")
        await pilot.pause(0.3)
        view = app.query_one(AppsView)
        assert view.grouped
        await pilot.press("enter")
        await pilot.pause(0.2)
        assert not view.grouped and view.only_app is not None
        await pilot.press("escape")
        await pilot.pause(0.2)
        assert view.grouped and view.only_app is None
        await pilot.press("g", "m", "slash")
        await pilot.press(*"py")
        await pilot.pause(0.2)
        assert view.filter_text == "py"


async def test_history_time_travel(app):
    async with app.run_test(size=(140, 45)) as pilot:
        await pilot.press("4")
        await pilot.pause(0.5)
        chart = app.query_one(HistoryChart)
        assert chart.follow and chart.series and any(chart.series)
        await pilot.press("shift+left", "shift+left")
        assert not chart.follow
        await pilot.press("left_square_bracket")  # previous event (the SSH burst 30 min ago)
        await pilot.pause(0.2)
        assert abs(chart.cursor_ts - (time.time() - 1800)) < 120
        await pilot.press("minus")  # zoom out to 6h
        assert chart.span == 6 * 3600
        await pilot.press("end")
        assert chart.follow
