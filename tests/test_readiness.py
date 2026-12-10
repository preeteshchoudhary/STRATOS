"""Exercise host-port rediscovery across a Compose restart."""
import subprocess
import unittest
from unittest.mock import patch

import acceptance


class PublishedPort(unittest.TestCase):
    def test_recovers_when_restart_reassigns_port(self):
        ports = ["127.0.0.1:49152", "127.0.0.1:49153"]
        mappings = [subprocess.CompletedProcess([], 0, port, "") for port in ports]
        with patch.object(acceptance, "compose", side_effect=mappings), \
             patch.object(acceptance, "request", side_effect=[ConnectionRefusedError(), (204, {}, {})]) as probe, \
             patch.object(acceptance.time, "sleep"):
            self.assertEqual(acceptance.ready(), "http://" + ports[1])
        self.assertEqual([call.args[0] for call in probe.call_args_list], ["http://" + port for port in ports])

    def test_failure_preserves_diagnostics_before_teardown(self):
        def result(*args, **kwargs):
            output = {"port": "127.0.0.1:49153", "ps": "api exited", "logs": "database unavailable"}
            return subprocess.CompletedProcess([], 0, output[args[0]], "")
        with patch.object(acceptance, "compose", side_effect=result), \
             patch.object(acceptance, "request", return_value=(503, {}, {})), \
             patch.object(acceptance.time, "monotonic", side_effect=[0, 0, 61]), \
             patch.object(acceptance.time, "sleep"), self.assertRaises(RuntimeError) as caught:
            acceptance.ready()
        for detail in ["49153/readyz returned HTTP 503", "api exited", "database unavailable"]:
            self.assertIn(detail, str(caught.exception))
