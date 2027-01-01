"""Tests for scripts/oci_launch.py (GAP61-11).

Verifies oci_launch: core logic, boundaries, malformed/empty input,
pure/mocked fixtures.
Target scope: scripts/oci_launch.py.

Pure fixtures, no live network/keys/services.
"""
import sys
from pathlib import Path
from unittest.mock import patch, MagicMock

import pytest

sys.path.insert(0, "/opt/HydrogenBot/scripts")

import oci_launch as ol


# ---------------------------------------------------------------------------
# ssh_ingress_specs tests
# ---------------------------------------------------------------------------

class TestSshIngressSpecs:
    def test_valid_cidr_returns_rule(self):
        specs = ol.ssh_ingress_specs("198.51.100.7/32")
        assert len(specs) == 1
        r = specs[0]
        assert r["protocol"] == "6"
        assert r["source"] == "198.51.100.7/32"
        assert r["port_min"] == 22
        assert r["port_max"] == 22

    def test_cidr_with_host_bits_normalized(self):
        specs = ol.ssh_ingress_specs("198.51.100.0/24")
        assert specs[0]["source"] == "198.51.100.0/24"

    def test_ipv6_cidr(self):
        specs = ol.ssh_ingress_specs("2001:db8::/32")
        assert specs[0]["source"] == "2001:db8::/32"

    def test_invalid_cidr_raises(self):
        with pytest.raises(ValueError, match="is not a CIDR"):
            ol.ssh_ingress_specs("not-a-cidr")

    def test_empty_cidr_raises(self):
        with pytest.raises(ValueError, match="no --ssh-allow-cidr given"):
            ol.ssh_ingress_specs("")

    def test_world_open_rejected_by_default(self):
        with pytest.raises(ValueError, match="refusing world-open SSH"):
            ol.ssh_ingress_specs("0.0.0.0/0")

    def test_world_open_rejected_for_ipv6(self):
        with pytest.raises(ValueError, match="refusing world-open SSH"):
            ol.ssh_ingress_specs("::/0")

    def test_world_open_allowed_with_flag(self):
        specs = ol.ssh_ingress_specs("0.0.0.0/0", allow_world=True)
        assert len(specs) == 1
        assert specs[0]["source"] == "0.0.0.0/0"

    def test_world_open_v6_allowed_with_flag(self):
        specs = ol.ssh_ingress_specs("::/0", allow_world=True)
        assert specs[0]["source"] == "::/0"


# ---------------------------------------------------------------------------
# _is_ssh_rule tests
# ---------------------------------------------------------------------------

class TestIsSshRule:
    def test_ssh_rule_true(self):
        rule = MagicMock()
        rule.protocol = "6"
        rule.tcp_options.destination_port_range = MagicMock()
        rule.tcp_options.destination_port_range.min = 22
        rule.tcp_options.destination_port_range.max = 22
        assert ol._is_ssh_rule(rule) is True

    def test_ssh_rule_range_covers_22(self):
        rule = MagicMock()
        rule.protocol = "6"
        rule.tcp_options.destination_port_range = MagicMock()
        rule.tcp_options.destination_port_range.min = 1
        rule.tcp_options.destination_port_range.max = 100
        assert ol._is_ssh_rule(rule) is True

    def test_non_tcp_false(self):
        rule = MagicMock()
        rule.protocol = "1"
        rule.tcp_options = None
        assert ol._is_ssh_rule(rule) is False

    def test_no_port_range_false(self):
        rule = MagicMock()
        rule.protocol = "6"
        rule.tcp_options.destination_port_range = None
        assert ol._is_ssh_rule(rule) is False

    def test_port_above_22_false(self):
        rule = MagicMock()
        rule.protocol = "6"
        rule.tcp_options.destination_port_range = MagicMock()
        rule.tcp_options.destination_port_range.min = 23
        rule.tcp_options.destination_port_range.max = 100
        assert ol._is_ssh_rule(rule) is False

    def test_port_below_22_false(self):
        rule = MagicMock()
        rule.protocol = "6"
        rule.tcp_options.destination_port_range = MagicMock()
        rule.tcp_options.destination_port_range.min = 1
        rule.tcp_options.destination_port_range.max = 21
        assert ol._is_ssh_rule(rule) is False

    def test_missing_tcp_options_false(self):
        rule = MagicMock()
        rule.protocol = "6"
        del rule.tcp_options
        assert ol._is_ssh_rule(rule) is False


# ---------------------------------------------------------------------------
# Constants tests
# ---------------------------------------------------------------------------

class TestConstants:
    def test_shape(self):
        assert ol.SHAPE == "VM.Standard.A1.Flex"

    def test_ocpus_mem(self):
        assert ol.OCPUS == 4
        assert ol.MEM_GB == 24

    def test_vcn_name(self):
        assert ol.VCN_NAME == "superbot-vcn"

    def test_instance_name(self):
        assert ol.INSTANCE_NAME == "superbot-trader"

    def test_tag(self):
        assert ol.TAG == "superbot"


# ---------------------------------------------------------------------------
# _cfg tests
# ---------------------------------------------------------------------------

class TestCfg:
    def test_cfg_raises_when_no_oci(self, monkeypatch):
        monkeypatch.setattr(ol, "oci", None)
        with pytest.raises(SystemExit, match="the oci SDK is not installed"):
            ol._cfg(MagicMock())

    def test_cfg_reads_config_file(self, monkeypatch, tmp_path):
        monkeypatch.setattr(ol, "oci", MagicMock())
        cfg_file = tmp_path / "oci_config"
        cfg_file.write_text("[DEFAULT]\nuser=ocid1.user\nfingerprint=00:00\nkey_file=/tmp/key\ntenancy=ocid1.tenancy\nregion=us-phoenix-1\n")
        monkeypatch.setattr(ol.os.path, "expanduser", lambda p: str(cfg_file))
        mock_cfg = {"region": "us-phoenix-1", "user": "ocid1.user"}
        monkeypatch.setattr(ol.oci.config, "from_file", lambda *a, **k: mock_cfg)
        cfg = ol._cfg(MagicMock())
        assert cfg["region"] == "us-phoenix-1"


# ---------------------------------------------------------------------------
# main tests
# ---------------------------------------------------------------------------

class TestMain:
    def test_main_no_cidr_no_world_ssh_errors(self, monkeypatch, capsys):
        monkeypatch.setattr(sys, "argv", ["oci_launch.py"])
        monkeypatch.setenv("OCI_SSH_ALLOW_CIDR", "")
        with pytest.raises(SystemExit) as exc:
            ol.main()
        assert exc.value.code == 2

    def test_main_valid_cidr_but_no_oci_returns_2(self, monkeypatch, capsys):
        monkeypatch.setattr(sys, "argv", ["oci_launch.py", "--ssh-allow-cidr", "198.51.100.7/32"])
        monkeypatch.setattr(ol, "oci", None)
        rc = ol.main()
        assert rc == 2
        captured = capsys.readouterr()
        assert "the oci SDK is not installed" in captured.err

    def test_main_status_only(self, monkeypatch, capsys):
        monkeypatch.setattr(sys, "argv", ["oci_launch.py", "--status"])
        monkeypatch.setattr(ol, "oci", None)
        rc = ol.main()
        assert rc == 2
        captured = capsys.readouterr()
        assert "ERROR: the oci SDK is not installed" in captured.err

    def test_main_invalid_cidr_errors(self, monkeypatch):
        monkeypatch.setattr(sys, "argv", ["oci_launch.py", "--ssh-allow-cidr", "not-a-cidr"])
        with pytest.raises(SystemExit) as exc:
            ol.main()
        assert exc.value.code == 2

    def test_main_world_ssh_without_oci(self, monkeypatch, capsys):
        monkeypatch.setattr(sys, "argv", ["oci_launch.py", "--allow-world-ssh"])
        monkeypatch.setattr(ol, "oci", None)
        rc = ol.main()
        assert rc == 2


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
