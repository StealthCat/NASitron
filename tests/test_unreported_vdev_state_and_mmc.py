"""Regression tests for two field reports.

* OpenZFS 2.4.1 omits state/guid/path/vdev_type for leaf vdevs in
  ``zpool status -j -L``; a healthy pool raised a critical "Vdev ... is" alert.
* SD/eMMC devices have no SMART interface; smartctl failures raised a permanent
  "SMART data unavailable" alert and marked every collection partial.
"""

import json

import pytest

from app.alerts import evaluate_snapshot
from app.collector import SSHCollector
from app.db import SessionLocal, init_db
from app.devices import device_label, drive_health, is_mmc, smart_unsupported
from app.maintenance import _failed_leaf_vdevs
from app.models import Alert, Server
from app.parser import build_snapshot, parse_pool_status_json, parse_smart
from app.service import _merge_previous_subsystems

POOL_LIST = "hot\t1022202216448\t124554051584\t897648164864\t1\t12\t1.00\tONLINE\n"


def _text_status(leaf_state="ONLINE", pool_state="ONLINE"):
    return f"""  pool: hot
 state: {pool_state}
  scan: scrub repaired 0B in 00:12:31 with 0 errors on Sun Dec 13 00:36:32 2026
config:

\tNAME         STATE     READ WRITE CKSUM
\thot          {pool_state}       0     0     0
\t  /dev/sdc1  {leaf_state}       0     0     0

errors: No known data errors
"""


def _json_status(leaf_extra=None, pool_state="ONLINE"):
    """`zpool status -j --json-int -P -L` as OpenZFS 2.4.1 prints it."""
    leaf = {
        "name": "/dev/sdc1",
        "alloc_space": 124554051584,
        "total_space": 1022202216448,
        "def_space": 1022202216448,
        "rep_dev_size": 1022208245760,
        "phys_space": 1024208287232,
        "read_errors": 0,
        "write_errors": 0,
        "checksum_errors": 0,
        "slow_ios": 0,
    }
    leaf.update(leaf_extra or {})
    return json.dumps({"pools": {"hot": {
        "name": "hot",
        "state": pool_state,
        "vdevs": {"hot": {
            "name": "hot",
            "vdev_type": "root",
            "guid": 111,
            "state": pool_state,
            "read_errors": 0,
            "write_errors": 0,
            "checksum_errors": 0,
            "vdevs": {"/dev/sdc1": leaf},
        }},
    }}})


def _raw(text, json_text):
    ok = {"exit": 0, "stdout_truncated": False, "stderr_truncated": False}
    return {
        "zpool_list": {**ok, "stdout": POOL_LIST},
        "zpool_status": {"hot": {**ok, "stdout": text}},
        "zpool_status_json": {"hot": {**ok, "stdout": json_text}},
    }


def _alerts_for(snapshot, name, existing=()):
    init_db()
    with SessionLocal() as db:
        server = Server(name=name, host="127.0.0.1", username="n",
                        auth_type="password", enabled=False)
        db.add(server)
        db.commit()
        try:
            for key in existing:
                db.add(Alert(server_id=server.id, key=key, severity="warning",
                             title="Earlier alert", message="Earlier alert", active=True))
            db.commit()
            evaluate_snapshot(db, server, snapshot)
            db.commit()
            return {
                alert.key: (alert.severity, alert.title)
                for alert in db.query(Alert).filter(
                    Alert.server_id == server.id, Alert.active.is_(True)
                )
            }
        finally:
            db.delete(server)
            db.commit()


# --- OpenZFS 2.4.1: leaf vdev state missing from `zpool status -j -L` ---------


def test_missing_json_leaf_state_is_recovered_from_text_status():
    status = parse_pool_status_json(_json_status(), "hot", _text_status())
    leaf = next(v for v in status["vdevs"] if v["name"] == "/dev/sdc1")
    assert leaf["state"] == "ONLINE"
    assert leaf["leaf"] is True
    # Fields the JSON did report are kept.
    assert leaf["size_bytes"] == 1022208245760
    assert leaf["guid"] is None


def test_healthy_pool_without_json_leaf_state_raises_no_vdev_alert():
    snapshot = build_snapshot(_raw(_text_status(), _json_status()))
    pool = snapshot["pools"][0]
    assert all(v["state"] == "ONLINE" for v in pool["status"]["vdevs"])
    assert pool["status"]["structured"] is True
    assert snapshot["collection"]["pool_status_ok"] == ["hot"]

    alerts = _alerts_for(snapshot, "vdev-state-healthy")
    assert not [key for key in alerts if key.startswith("vdev.")]


def test_real_fault_is_still_critical_when_json_omits_leaf_state():
    snapshot = build_snapshot(
        _raw(_text_status("FAULTED", "DEGRADED"), _json_status(pool_state="DEGRADED"))
    )
    alerts = _alerts_for(snapshot, "vdev-state-faulted")
    assert alerts["vdev.state:hot:/dev/sdc1"] == ("critical", "Vdev /dev/sdc1 is FAULTED")


def test_unrecoverable_leaf_state_is_incomplete_monitoring_not_a_failure():
    # Structured status without leaf states and no usable text status.
    snapshot = build_snapshot(_raw("", _json_status()))
    collection = snapshot["collection"]
    assert collection["pool_status_ok"] == []
    assert "pool.status:hot" in {e["subsystem"] for e in collection["errors"]}

    alerts = _alerts_for(snapshot, "vdev-state-unknown")
    assert not [key for key in alerts if key.startswith("vdev.state:")]
    assert "collector.partial" in alerts


def test_structured_status_with_states_is_unchanged():
    json_text = _json_status({"state": "ONLINE", "guid": 222, "path": "/dev/sdc1",
                              "vdev_type": "disk"})
    snapshot = build_snapshot(_raw(_text_status(), json_text))
    leaf = snapshot["pools"][0]["status"]["vdevs"][-1]
    assert (leaf["state"], leaf["guid"], leaf["vdev_type"]) == ("ONLINE", "222", "disk")


def test_empty_vdev_state_never_raises_a_state_alert():
    snapshot = {
        "pools": [{"name": "hot", "health": "ONLINE", "capacity_pct": 12, "status": {
            "vdevs": [{"name": "/dev/sdc1", "state": "", "leaf": True, "role": "data"}],
            "scrub_finished_at": None,
        }}],
        "drives": [],
        "collection": {"errors": [], "pool_status_ok": ["hot"]},
    }
    assert _alerts_for(snapshot, "vdev-state-empty") == {}


def test_replacement_inventory_falls_back_to_guid_listing_without_json_leaf_guid():
    text = """  pool: hot
 state: DEGRADED
config:

        NAME           STATE     READ WRITE CKSUM
        hot            DEGRADED     0     0     0
          mirror-0     DEGRADED     0     0     0
            /dev/sdc1  FAULTED      3     0     0
            /dev/sdd1  ONLINE       0     0     0

errors: No known data errors
"""
    guid_text = (
        text.replace("hot            DEGRADED", "100            DEGRADED")
        .replace("mirror-0     DEGRADED", "200          DEGRADED")
        .replace("/dev/sdc1  FAULTED", "300        FAULTED")
        .replace("/dev/sdd1  ONLINE", "400        ONLINE")
    )
    leaf = {"read_errors": 0, "write_errors": 0, "checksum_errors": 0}
    json_text = json.dumps({"pools": {"hot": {"state": "DEGRADED", "vdevs": {"hot": {
        "name": "hot", "vdev_type": "root", "guid": 100, "state": "DEGRADED",
        "vdevs": {"mirror-0": {
            "name": "mirror-0", "vdev_type": "mirror", "guid": 200, "state": "DEGRADED",
            "vdevs": {
                "/dev/sdc1": {"name": "/dev/sdc1", **leaf, "read_errors": 3},
                "/dev/sdd1": {"name": "/dev/sdd1", **leaf},
            },
        }},
    }}}}})

    failed = _failed_leaf_vdevs("hot", text, json_text, guid_text)
    assert [(f["device"], f["guid"], f["state"]) for f in failed] == [
        ("/dev/sdc1", "300", "FAULTED")
    ]


# --- SD/eMMC and other devices without a SMART interface ----------------------


@pytest.mark.parametrize(
    "disk,expected",
    [
        ({"path": "/dev/mmcblk0"}, True),
        ({"name": "mmcblk1", "kname": "mmcblk1"}, True),
        ({"path": "/dev/mmcblk0boot0"}, True),
        ({"path": "/dev/mmcblk0rpmb"}, True),
        ({"path": "/dev/sdb", "tran": "mmc"}, True),
        ({"path": "/dev/sdb", "transport": "MMC"}, True),
        ({"path": "/dev/sda", "transport": "usb"}, False),
        ({"path": "/dev/nvme0n1", "transport": "nvme"}, False),
        ({"path": "/dev/zd0"}, False),
        ({}, False),
    ],
)
def test_mmc_identification(disk, expected):
    assert is_mmc(disk) is expected


def test_collector_never_runs_smartctl_on_mmc_devices():
    nodes = [
        {"path": "/dev/mmcblk0", "type": "disk", "tran": "mmc",
         "children": [{"path": "/dev/mmcblk0p1", "type": "part"}]},
        {"path": "/dev/mmcblk0boot0", "type": "disk"},
        {"path": "/dev/sda", "type": "disk", "tran": "usb"},
    ]
    assert SSHCollector._disk_paths(nodes) == ["/dev/sda"]


def _mmc_snapshot(smart_sampled=True):
    nodes = [
        {"name": "mmcblk0", "path": "/dev/mmcblk0", "type": "disk", "tran": "mmc",
         "size": 31914983424, "serial": "0x1234abcd"},
        {"name": "sda", "path": "/dev/sda", "type": "disk", "tran": "usb",
         "size": 1024209543168, "serial": "SSD1"},
    ]
    smart_ok = json.dumps({"smartctl": {"exit_status": 0},
                           "smart_status": {"passed": True}})
    return build_snapshot({
        "lsblk": {"exit": 0, "stdout": json.dumps({"blockdevices": nodes})},
        "smart_sampled": smart_sampled,
        "smart_inventory_ok": True,
        "smart_attempted_count": 1,
        "smart": {"/dev/sda": {"stdout": smart_ok, "exit": 0}} if smart_sampled else {},
    })


@pytest.mark.parametrize("smart_sampled", [True, False])
def test_mmc_device_is_not_supported_and_never_a_collection_error(smart_sampled):
    snapshot = _mmc_snapshot(smart_sampled)
    by_path = {d["path"]: d for d in snapshot["drives"]}
    # Still inventoried with its capacity.
    assert by_path["/dev/mmcblk0"]["size_bytes"] == 31914983424
    assert by_path["/dev/mmcblk0"]["smart"] == {
        "data_available": False,
        "not_supported": True,
    }
    assert not [e for e in snapshot["collection"]["errors"]
                if e["subsystem"].startswith("smart")]
    if smart_sampled:
        assert by_path["/dev/sda"]["smart"]["smart_passed"] is True


def test_mmc_device_reads_as_not_supported_in_the_interface():
    mmc = {d["path"]: d for d in _mmc_snapshot()["drives"]}["/dev/mmcblk0"]
    assert drive_health(mmc) == ("unknown", "SMART not supported")
    assert device_label(mmc) == "SD/eMMC"
    assert smart_unsupported(mmc) is True
    # A drive whose SMART read simply failed is still reported as such.
    failed = {"path": "/dev/sda", "smart": {"data_available": False, "command_exit": 2}}
    assert smart_unsupported(failed) is False
    assert drive_health(failed) == ("unknown", "Unknown")


def test_mmc_device_raises_no_alert_and_resolves_alerts_from_earlier_versions():
    snapshot = _mmc_snapshot()
    snapshot["pools"] = []
    snapshot["collection"]["errors"] = []
    alerts = _alerts_for(
        snapshot,
        "mmc-no-smart-alert",
        existing=["drive.smart_unavailable:0x1234abcd", "collector.partial"],
    )
    assert alerts == {}


def test_previous_smart_failure_is_not_carried_onto_an_unsupported_device():
    snapshot = _mmc_snapshot()
    previous = {"drives": [{
        "path": "/dev/mmcblk0",
        "serial": "0x1234abcd",
        "smart": {"data_available": False, "command_exit": 1,
                  "exit_findings": ["command_line_error"], "sampled_at": "old"},
    }]}
    _merge_previous_subsystems(snapshot, previous)
    mmc = {d["path"]: d for d in snapshot["drives"]}["/dev/mmcblk0"]
    assert mmc["smart"] == {"data_available": False, "not_supported": True}
    assert not [s for s in snapshot["collection"]["stale_subsystems"]
                if s.startswith("smart:")]


def test_smartctl_unknown_device_type_is_unsupported_not_a_failed_read():
    unsupported = json.dumps({"smartctl": {"exit_status": 1, "messages": [
        {"string": "/dev/vda: Unable to detect device type", "severity": "error"}]}})
    result = parse_smart(unsupported, 1)
    assert result["data_available"] is False
    assert result["not_supported"] is True

    # Plain-text output (older smartctl without JSON for this error).
    assert parse_smart("/dev/vda: Unable to detect device type\n", 1)["not_supported"] is True

    # Real read failures stay failures.
    open_failed = json.dumps({"smartctl": {"exit_status": 2, "messages": [
        {"string": "Smartctl open device: /dev/sdz failed: Permission denied",
         "severity": "error"}]}})
    assert "not_supported" not in parse_smart(open_failed, 2)
    assert "not_supported" not in parse_smart("", 1)


def test_dynamically_unsupported_device_is_not_a_collection_error_or_alert():
    nodes = [{"name": "vda", "path": "/dev/vda", "type": "disk", "serial": "VD1"}]
    unsupported = json.dumps({"smartctl": {"exit_status": 1, "messages": [
        {"string": "/dev/vda: Unable to detect device type", "severity": "error"}]}})
    snapshot = build_snapshot({
        "lsblk": {"exit": 0, "stdout": json.dumps({"blockdevices": nodes})},
        "smart_sampled": True,
        "smart_inventory_ok": True,
        "smart_attempted_count": 1,
        "smart": {"/dev/vda": {"stdout": unsupported, "exit": 1}},
    })
    assert not [e for e in snapshot["collection"]["errors"]
                if e["subsystem"].startswith("smart")]
    assert drive_health(snapshot["drives"][0]) == ("unknown", "SMART not supported")

    snapshot["pools"] = []
    snapshot["collection"]["errors"] = []
    alerts = _alerts_for(snapshot, "virtio-no-smart-alert",
                         existing=["drive.smart_unavailable:VD1"])
    assert alerts == {}


def test_smart_cycle_completes_on_a_host_with_only_unsupported_devices(monkeypatch):
    import app.service as service

    init_db()
    nodes = [{"name": "mmcblk0", "path": "/dev/mmcblk0", "type": "disk", "tran": "mmc"}]
    raw = {
        "zpool_list": {"exit": 0, "stdout": ""},
        "lsblk": {"exit": 0, "stdout": json.dumps({"blockdevices": nodes})},
        "smart_sampled": True,
        "smart_inventory_ok": True,
        "smart_attempted_count": 0,
        "smart": {},
    }

    class FakeCollector:
        def __init__(self, server):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def collect(self, include_smart=False):
            assert include_smart is True
            return dict(raw)

    monkeypatch.setattr(service, "SSHCollector", FakeCollector)
    with SessionLocal() as db:
        server = Server(name="mmc-only-smart-cycle", host="127.0.0.1",
                        username="n", auth_type="password", enabled=False)
        db.add(server)
        db.commit()
        try:
            assert server.last_smart_at is None
            service.collect_server(db, server.id)
            db.refresh(server)
            # Otherwise every poll would repeat the full SMART cycle forever.
            assert server.last_smart_at is not None
        finally:
            db.delete(server)
            db.commit()



def test_mmc_device_pages_show_not_supported_instead_of_unknown():
    from datetime import datetime, timezone

    from fastapi.testclient import TestClient

    from app.main import app
    from app.models import CurrentState
    from app.security import csrf_token

    mmc = {d["path"]: d for d in _mmc_snapshot()["drives"]}["/dev/mmcblk0"]
    with TestClient(app) as client:
        client.post("/login", data={"username": "ci-admin", "password": "ci-password-strong",
                                    "csrf_token": csrf_token(), "next": "/"},
                    follow_redirects=False)
        with SessionLocal() as db:
            server = Server(name="mmc-pages", host="localhost", username="test", enabled=False)
            db.add(server)
            db.flush()
            sid = server.id
            db.add(CurrentState(
                server_id=sid,
                captured_at=datetime.now(timezone.utc).replace(tzinfo=None),
                payload_json=json.dumps({"drives": [mmc]}),
            ))
            db.commit()
        try:
            page = client.get("/drives")
            assert page.status_code == 200
            assert "SMART not supported" in page.text
            assert "SD/eMMC" in page.text
            # Still a physical drive, but not counted as needing SMART attention.
            assert 'Physical drives</div><div class="metric-value">1</div>' in page.text
            assert '<div class="metric-sub">0 unknown</div>' in page.text

            page = client.get(f"/servers/{sid}/drive?identity=0x1234abcd")
            assert page.status_code == 200
            assert "SMART not supported" in page.text
            assert "Not supported by this device" in page.text
            assert "Temperature history" not in page.text
            assert "Not supported: True" not in page.text
        finally:
            with SessionLocal() as db:
                db.delete(db.get(Server, sid))
                db.commit()


def test_dynamically_unsupported_device_stays_unsupported_between_smart_cycles():
    nodes = [{"name": "vda", "path": "/dev/vda", "type": "disk", "serial": "VD1"}]
    lsblk = {"exit": 0, "stdout": json.dumps({"blockdevices": nodes})}
    learned = {"data_available": False, "not_supported": True, "command_exit": 1,
               "exit_findings": ["command_line_error"], "sampled_at": "earlier",
               "stale": False}
    previous = {"drives": [{"path": "/dev/vda", "serial": "VD1", "smart": learned}]}

    # A poll without a SMART cycle keeps the learned state and is not stale.
    snapshot = build_snapshot({"lsblk": lsblk, "smart_sampled": False})
    _merge_previous_subsystems(snapshot, previous)
    drive = snapshot["drives"][0]
    assert drive["smart"] == learned
    assert drive_health(drive) == ("unknown", "SMART not supported")

    # A later genuine read failure is reported as a failure again.
    snapshot = build_snapshot({
        "lsblk": lsblk,
        "smart_sampled": True,
        "smart_inventory_ok": True,
        "smart": {"/dev/vda": {"stdout": "", "exit": 2}},
    })
    _merge_previous_subsystems(snapshot, previous)
    drive = snapshot["drives"][0]
    assert "not_supported" not in drive["smart"]
    assert drive["smart"]["data_available"] is False
    assert "smart:VD1" in {e["subsystem"] for e in snapshot["collection"]["errors"]}
