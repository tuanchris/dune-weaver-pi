"""
File names that arrive in a request must never reach outside the folder they
belong to, and the Wi-Fi password must never reach the log.
"""
import logging
import subprocess
from unittest.mock import AsyncMock, patch

import pytest

from modules.core import pattern_manager
from modules.core.state import state


@pytest.fixture
def box(tmp_path, monkeypatch):
    """A patterns folder with a file beside it that no request may touch."""
    import main

    patterns = tmp_path / "patterns"
    (patterns / "custom_patterns").mkdir(parents=True)
    (patterns / "ok.thr").write_text("0 0\n1 1\n")
    (tmp_path / "custom").mkdir()
    (tmp_path / "secret.thr").write_text("do not touch")

    monkeypatch.setattr(pattern_manager, "THETA_RHO_DIR", str(patterns))
    monkeypatch.setattr(main, "THETA_RHO_DIR", str(patterns))
    monkeypatch.setattr(main, "CUSTOM_BRANDING_DIR", str(tmp_path / "custom"))
    monkeypatch.setattr(main, "generate_image_preview", AsyncMock(return_value=True))
    monkeypatch.setattr(state, "save", lambda: None)
    for name in ("custom_logo", "custom_clear_from_in", "custom_clear_from_out"):
        monkeypatch.setattr(state, name, None)
    return tmp_path


def everything(box):
    return {p.relative_to(box).as_posix(): p.read_bytes() for p in box.rglob("*") if p.is_file()}


@pytest.mark.asyncio
@pytest.mark.parametrize("name", [
    "../../evil.thr", "../ok.thr", "sub/evil.thr", "..\\..\\evil.thr", "/tmp/dw_evil.thr", "evil.py", ".thr/..",
])
async def test_upload_refuses_anything_but_a_plain_thr_name(async_client, box, name):
    before = everything(box)
    response = await async_client.post("/upload_theta_rho", files={"file": (name, b"0 0\n")})
    assert response.status_code == 400
    assert everything(box) == before


@pytest.mark.asyncio
async def test_upload_still_accepts_a_normal_file(async_client, box):
    response = await async_client.post("/upload_theta_rho", files={"file": ("My star (2).THR", b"0 0\n")})
    assert response.status_code == 200
    assert (box / "patterns/custom_patterns/My star (2).THR").read_text() == "0 0\n"


def escapes(box):
    return ["../secret.thr", "patterns/../../secret.thr", "..\\secret.thr", str(box / "secret.thr")]


@pytest.mark.asyncio
@pytest.mark.parametrize("which", range(4))
@pytest.mark.parametrize("route", ["/delete_theta_rho_file", "/get_theta_rho_coordinates", "/preview_thr"])
async def test_routes_refuse_paths_outside_patterns(async_client, box, route, which):
    before = everything(box)
    response = await async_client.post(route, json={"file_name": escapes(box)[which]})
    assert response.status_code >= 400
    assert "do not touch" not in response.text
    assert everything(box) == before


@pytest.mark.asyncio
async def test_preview_does_not_create_folders_outside_the_cache(async_client, box):
    with patch("main.get_cache_path") as get_cache_path:
        response = await async_client.get("/preview/..--..--elsewhere--x.thr")
    assert response.status_code == 400
    get_cache_path.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("which", range(4))
@pytest.mark.parametrize("key", ["custom_clear_from_in", "custom_clear_from_out"])
async def test_custom_clear_patterns_stay_in_patterns(async_client, box, key, which):
    bad = escapes(box)[which]
    for call in (
        async_client.patch("/api/settings", json={"patterns": {key: bad}}),
        async_client.post("/api/custom_clear_patterns", json={key: bad}),
    ):
        await call
        stored = getattr(state, key)
        assert stored is None or not (box / "patterns" / stored).exists()


@pytest.mark.asyncio
async def test_custom_clear_patterns_still_work(async_client, box):
    for value, stored in (("ok.thr", "ok.thr"), ("", None)):
        response = await async_client.patch("/api/settings", json={"patterns": {"custom_clear_from_in": value}})
        assert response.status_code == 200
        assert state.custom_clear_from_in == stored


@pytest.mark.asyncio
async def test_removing_or_replacing_the_logo_only_deletes_logos(async_client, box):
    svg = ("logo.svg", b'<svg xmlns="http://www.w3.org/2000/svg"/>', "image/svg+xml")
    for bad in ("../secret.thr", str(box / "secret.thr")):
        state.custom_logo = bad
        await async_client.delete("/api/custom-logo")
        state.custom_logo = bad
        await async_client.post("/api/upload-logo", files={"file": svg})
        assert (box / "secret.thr").exists()

    (box / "custom/logo-1.webp").write_bytes(b"x")
    state.custom_logo = "logo-1.webp"
    assert (await async_client.delete("/api/custom-logo")).status_code == 200
    assert not (box / "custom/logo-1.webp").exists()


def test_wifi_password_is_not_logged(caplog):
    from modules.wifi import manager

    # nmcli repeats a password it rejects in its own error text.
    failed = subprocess.CompletedProcess([], 1, "", "Error: 'hunter2secret' is not a valid PSK.")
    caplog.set_level(logging.DEBUG)
    with patch.object(manager.subprocess, "run", return_value=failed) as run:
        for call in (manager.run_nmcli, manager.run_nmcli_check):
            call("con", "add", "ssid", "Home", "wifi-sec.psk", "hunter2secret")
    assert "hunter2secret" in run.call_args.args[0]  # nmcli itself still gets it
    assert "Home" in caplog.text
    assert "hunter2secret" not in caplog.text


@pytest.mark.parametrize("call", ["save_network:Home", "set_hotspot_password"])
def test_wifi_password_is_not_logged_when_nmcli_hangs(caplog, call):
    from modules.wifi import manager

    def hang(cmd, timeout, **_):
        raise subprocess.TimeoutExpired(cmd, timeout)

    caplog.set_level(logging.DEBUG)
    with patch.object(manager.subprocess, "run", side_effect=hang):
        name, *args = call.split(":")
        result = getattr(manager, name)(*args, "hunter2secret")
    assert result["success"] is False
    assert "hunter2secret" not in caplog.text + str(result)


class FakeBoard:
    """Stands in for FluidNCClient; remembers the password each address was sent."""
    sent = []
    locked = False

    def __init__(self, url, api_key=None, **_):
        FakeBoard.sent.append((url, api_key))
        self.uploads = []

    def reachable(self):
        return True

    def file_exists(self, _path):
        return False

    def upload_file(self, path, data, _directory):
        self.uploads.append((path, data))


def test_host_files_outside_patterns_are_never_uploaded_to_the_board(box, monkeypatch):
    from modules.core import board_settings

    board = FakeBoard("http://board")
    monkeypatch.setattr(state, "conn", board)
    for bad in escapes(box):
        pattern_manager._ensure_on_board(bad, "/patterns/x.thr")
        state.custom_clear_from_in = bad  # as an older version could have saved it
        board_settings.push_custom_clears(board)
    assert board.uploads == []

    pattern_manager._ensure_on_board("ok.thr", "/patterns/ok.thr")
    assert board.uploads == [("/patterns/ok.thr", b"0 0\n1 1\n")]


@pytest.mark.asyncio
@pytest.mark.parametrize("body, sent, kept", [
    ({"port": "http://other"}, None, None),                       # another address: not its password
    ({"port": "http://board"}, "s3cret", "s3cret"),               # same board: reconnects as before
    ({"port": ""}, "s3cret", "s3cret"),                           # blank: the saved board
    ({"port": "http://other", "password": "new1"}, "new1", "new1"),
])
async def test_saved_password_only_goes_to_the_board_it_belongs_to(async_client, box, monkeypatch, body, sent, kept):
    for name, value in (("board_url", "http://board"), ("board_api_key", "s3cret"), ("conn", None),
                        ("port", None), ("user_disconnected", False), ("board_locked", False)):
        monkeypatch.setattr(state, name, value)
    FakeBoard.sent = []
    with patch("modules.connection.fluidnc_client.FluidNCClient", FakeBoard), \
         patch("main.connection_manager.device_init", return_value=True):
        response = await async_client.post("/connect", json=body)
    assert response.status_code == 200
    assert [key for _, key in FakeBoard.sent] == [sent]
    # The reconnect loop resends whatever is kept, so it must be right too.
    assert state.board_api_key == kept


@pytest.mark.asyncio
async def test_sd_style_paths_still_reach_the_pattern(async_client, box):
    response = await async_client.post("/get_theta_rho_coordinates", json={"file_name": "/patterns/ok.thr"})
    assert response.status_code == 200
