import sys, types

if "aiohttp" not in sys.modules:
    try:
        import aiohttp  # noqa: F401
    except ImportError:
        stub = types.ModuleType("aiohttp")
        for n in ("ClientSession", "ClientResponse", "BasicAuth"):
            setattr(stub, n, object)
        stub.ClientError = Exception
        stub.ClientTimeout = lambda **k: None
        sys.modules["aiohttp"] = stub

import pytest

from cloud_indexer.rclone_manager import RcloneError, RcloneManager, classify


def test_local_and_wrappers_are_hidden():
    dump = {
        "gd": {"type": "drive"},
        "loc": {"type": "local"},
        "enc": {"type": "crypt", "remote": "gd:x"},
        "bad": {"type": "alias", "remote": "loc:/data"},
        "ssh": {"type": "sftp", "ssh": "ssh host"},
    }
    visible, hidden = classify(dump, False)
    assert set(visible) == {"gd", "enc"}
    assert set(hidden) == {"loc", "bad", "ssh"}


def test_fs_and_path_validation():
    m = RcloneManager("/tmp/none.conf")
    m.remotes = {"gd": {"type": "drive"}}
    assert m.check_fs("gd:") == "gd:"
    for bad in ("gd", "gd:x", ":local:", "other:", None):
        with pytest.raises(RcloneError):
            m.check_fs(bad)
    assert m.check_path("/a/b/") == "a/b"
    with pytest.raises(RcloneError):
        m.check_path("a/../b")


def test_conf_validation():
    RcloneManager.validate_conf("[a]\ntype = drive\n")
    with pytest.raises(RcloneError):
        RcloneManager.validate_conf("not a config")
