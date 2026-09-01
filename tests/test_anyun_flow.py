from __future__ import annotations

import json
import os
import tempfile
import unittest
from unittest import mock

import yaml

from apps.anyun import main as anyun_main
from apps.anyun.api.anyun import AnyunApiError
from apps.anyun.services.harvest_flow import DeviceAccount, HarvestedNode, HarvestFlow


class _FakeClient:
    """只实现 HarvestFlow 用到的四个成员。"""

    def __init__(self, nodes, links_by_id, *, fail_ids=()):
        self.device_uid = "c" * 32
        self.token = "tok"
        self.device_name = "iPhone13,4"
        self.os_version = "16.2"
        self.device_type = "ios"
        self._nodes = nodes
        self._links = links_by_id
        self._fail = set(fail_ids)
        self.logged_in = False

    def device_login(self):
        self.logged_in = True
        return self.token

    def node_list(self):
        return self._nodes

    def connect(self, node_id):
        if node_id in self._fail:
            raise AnyunApiError("connect failed")
        return self._links.get(node_id, [])


def _account(nodes=None) -> DeviceAccount:
    return DeviceAccount(
        device_uid="d" * 32,
        token="tok",
        device_name="iPhone13,4",
        os_version="16.2",
        device_type="ios",
        created_at="2026-08-29T21:00:00",
        nodes=nodes if nodes is not None else [HarvestedNode(1, "日本-01", "日本", ["vless://a"])],
    )


class HarvestFlowTests(unittest.TestCase):
    def test_happy_path_collects_all_links(self):
        client = _FakeClient(
            [{"id": 1, "nodeName": "日本-01", "region": "日本"}, {"id": 2, "nodeName": "美国-01", "region": "美国"}],
            {1: ["vless://a"], 2: ["vless://b", "vless://c"]},
        )
        account = HarvestFlow(client).run()
        self.assertTrue(client.logged_in)
        self.assertEqual(len(account.nodes), 2)
        self.assertEqual(account.links, ["vless://a", "vless://b", "vless://c"])
        self.assertEqual(account.device_uid, "c" * 32)

    def test_single_node_failure_does_not_abort_round(self):
        client = _FakeClient(
            [{"id": 1, "nodeName": "n1"}, {"id": 2, "nodeName": "n2"}],
            {2: ["vless://b"]},
            fail_ids=(1,),
        )
        account = HarvestFlow(client).run()
        self.assertEqual(account.links, ["vless://b"])

    def test_node_returning_no_links_is_skipped(self):
        client = _FakeClient([{"id": 1, "nodeName": "n1"}, {"id": 2, "nodeName": "n2"}], {2: ["vless://b"]})
        self.assertEqual(len(HarvestFlow(client).run().nodes), 1)

    def test_empty_node_list_raises(self):
        with self.assertRaises(AnyunApiError):
            HarvestFlow(_FakeClient([], {})).run()

    def test_all_nodes_failing_raises(self):
        client = _FakeClient([{"id": 1, "nodeName": "n1"}], {}, fail_ids=(1,))
        with self.assertRaises(AnyunApiError):
            HarvestFlow(client).run()

    def test_node_name_falls_back_to_id(self):
        client = _FakeClient([{"id": 42}], {42: ["vless://a"]})
        self.assertEqual(HarvestFlow(client).run().nodes[0].name, "42")


class DeviceAccountTests(unittest.TestCase):
    def test_to_dict_counts_nodes_and_links(self):
        account = _account([
            HarvestedNode(1, "n1", "日本", ["vless://a", "vless://b"]),
            HarvestedNode(2, "n2", "美国", ["vless://c"]),
        ])
        data = account.to_dict()
        self.assertEqual(data["node_count"], 2)
        self.assertEqual(data["link_count"], 3)
        self.assertEqual(data["token"], "tok")
        self.assertEqual(data["nodes"][0]["links"], ["vless://a", "vless://b"])

    def test_links_flattens_in_node_order(self):
        account = _account([HarvestedNode(1, "n1", "", ["a"]), HarvestedNode(2, "n2", "", ["b", "c"])])
        self.assertEqual(account.links, ["a", "b", "c"])


class SaveAccountTests(unittest.TestCase):
    def test_writes_devices_jsonl_and_nodes_txt(self):
        with tempfile.TemporaryDirectory() as tmp:
            anyun_main._save_account(_account(), tmp)
            day = os.listdir(tmp)[0]
            out = os.path.join(tmp, day)
            self.assertEqual(sorted(os.listdir(out)), ["devices.jsonl", "nodes.txt"])
            record = json.loads(open(os.path.join(out, "devices.jsonl"), encoding="utf-8").read().strip())
            self.assertEqual(record["device_uid"], "d" * 32)
            self.assertEqual(open(os.path.join(out, "nodes.txt"), encoding="utf-8").read().strip(), "vless://a")

    def test_does_not_touch_accounts_jsonl(self):
        """bitdeer/grok 在同一目录写 accounts.jsonl，schema 不同，绝不能混写。"""
        with tempfile.TemporaryDirectory() as tmp:
            anyun_main._save_account(_account(), tmp)
            day = os.listdir(tmp)[0]
            self.assertNotIn("accounts.jsonl", os.listdir(os.path.join(tmp, day)))

    def test_appends_across_runs(self):
        with tempfile.TemporaryDirectory() as tmp:
            anyun_main._save_account(_account(), tmp)
            anyun_main._save_account(_account(), tmp)
            out = os.path.join(tmp, os.listdir(tmp)[0])
            self.assertEqual(len(open(os.path.join(out, "devices.jsonl"), encoding="utf-8").read().strip().splitlines()), 2)
            self.assertEqual(len(open(os.path.join(out, "nodes.txt"), encoding="utf-8").read().strip().splitlines()), 2)


class BuildClientTests(unittest.TestCase):
    def test_reads_device_constants_from_config(self):
        cfg = {
            "api": {"base_url": "https://example.test"},
            "device": {"name": "iPhone99", "os_version": "18.0", "type": "ios", "user_agent": "ua/1"},
            "timeout": 7,
            "retries": 5,
        }
        with mock.patch("apps.anyun.main.AnyunClient") as factory:
            anyun_main._build_client(cfg, proxy="", task_logger=mock.Mock())
        kwargs = factory.call_args.kwargs
        self.assertEqual(kwargs["base_url"], "https://example.test")
        self.assertEqual(kwargs["device_name"], "iPhone99")
        self.assertEqual(kwargs["user_agent"], "ua/1")
        self.assertEqual(kwargs["timeout"], 7.0)
        self.assertEqual(kwargs["retries"], 5)

    def test_falls_back_to_module_defaults(self):
        with mock.patch("apps.anyun.main.AnyunClient") as factory:
            anyun_main._build_client({}, proxy="", task_logger=mock.Mock())
        kwargs = factory.call_args.kwargs
        self.assertEqual(kwargs["base_url"], "https://api.anyunvpn.com")
        self.assertIn("CFNetwork", kwargs["user_agent"])


class MainTests(unittest.TestCase):
    def _config(self, tmp: str) -> str:
        path = os.path.join(tmp, "flat.yaml")
        with open(path, "w", encoding="utf-8") as f:
            yaml.safe_dump({"output": {"dir": os.path.join(tmp, "out")}}, f)
        return path

    def test_rejects_non_positive_count(self):
        with self.assertRaises(SystemExit):
            anyun_main.main(["--count", "0"])

    def test_runs_once_per_count_and_returns_zero(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(anyun_main, "_run_one_harvest", return_value=True) as run:
                code = anyun_main.main(["--count", "3", "--config", self._config(tmp)])
        self.assertEqual(code, 0)
        self.assertEqual(run.call_count, 3)

    def test_returns_one_when_any_round_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(anyun_main, "_run_one_harvest", side_effect=[True, False]):
                code = anyun_main.main(["--count", "2", "--config", self._config(tmp)])
        self.assertEqual(code, 1)

    def test_round_failure_is_contained(self):
        """单轮抛异常不能把整个进程带崩。"""
        with tempfile.TemporaryDirectory() as tmp:
            cfg = {"output": {"dir": os.path.join(tmp, "out")}}
            with mock.patch.object(anyun_main, "log_exit"), \
                 mock.patch.object(anyun_main, "_build_client", side_effect=AnyunApiError("down")):
                self.assertFalse(anyun_main._run_one_harvest(1, cfg=cfg))

    def test_client_is_closed_even_on_failure(self):
        client = mock.Mock()
        with mock.patch.object(anyun_main, "log_exit"), \
             mock.patch.object(anyun_main, "_build_client", return_value=client), \
             mock.patch("apps.anyun.main.HarvestFlow") as flow:
            flow.return_value.run.side_effect = AnyunApiError("down")
            self.assertFalse(anyun_main._run_one_harvest(1, cfg={}))
        client.close.assert_called_once()


if __name__ == "__main__":
    unittest.main()
