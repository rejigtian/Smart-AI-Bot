"""Exercise the real agent loop with deterministic transport and model responses."""
import asyncio
import base64
import io
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from PIL import Image

from core.test_agent import TestCaseAgent as Agent, _settle_delay
from core.test_parser import Step, TestCaseData as Case


def image(color):
    buf = io.BytesIO()
    Image.new("RGB", (120, 240), color).save(buf, "PNG")
    return buf.getvalue()


def reply(name="mark_done", **args):
    fn = SimpleNamespace(name=name, arguments=json.dumps(args))
    call = SimpleNamespace(id="cmd", function=fn)
    message = SimpleNamespace(content="", tool_calls=[call], model_dump=lambda **_: {
        "role": "assistant", "tool_calls": [{"id": call.id, "type": "function", "function": vars(fn)}],
    })
    return SimpleNamespace(choices=[SimpleNamespace(message=message)])


class ExecutionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.ready = ("Page: Settings", [{"index": 1, "cx": 30, "cy": 40}])
        self.device = SimpleNamespace(
            platform="android", screen_width=120, screen_height=240,
            screenshot=AsyncMock(return_value=image("green")),
            get_ui_state=AsyncMock(return_value=self.ready),
        )
        self.agent = Agent(self.device, "openai", "test", max_steps=4)
        self.kb = self.mock("core.test_agent.TestCaseAgent._retrieve_kb", ("", "empty"))
        self.plan = self.mock("agent.planner.resilient_completion", None)
        self.model = self.mock("core.test_agent.resilient_completion", reply(status="pass"))
        self.verify = self.mock("core.test_agent.LLMVerifier.verify", (True, "visible", "", ""))
        self.sleep = self.mock("asyncio.sleep", None)

    def mock(self, target, value):
        stub = patch(target, new=AsyncMock(return_value=value))
        self.addCleanup(stub.stop)
        return stub.start()

    async def test_short_checkpoints_keep_context_and_verify_individually(self):
        case = Case("settings", "done", steps=[Step("Open settings", "Settings"), Step("Tap Wi-Fi", "Wi-Fi")])
        result = await self.agent.run(case)
        self.assertEqual(result.status, "pass", result.reason)
        self.assertEqual(self.verify.await_count, 2)
        self.assertEqual(self.model.await_count, 2)
        self.plan.assert_not_awaited()
        self.assertEqual([c.args[0] for c in self.kb.await_args_list], ["Open settings Settings", "Tap Wi-Fi Wi-Fi"])
        messages = self.model.await_args_list[1].kwargs["base_kwargs"]["messages"]
        self.assertIn("Previous context: SubGoal 1 (pass)", str(messages))

    async def test_failed_checkpoint_aborts_before_second(self):
        self.model.return_value = reply(status="fail", reason="not visible")
        result = await self.agent.run(Case("two", "done", steps=[Step("one", "A"), Step("two", "B")]))
        self.assertEqual(result.status, "fail", result.reason)
        self.model.assert_awaited_once()

    async def test_loading_refreshes_screenshot_and_tree(self):
        self.device.screenshot.side_effect = [image("red"), image("green")]
        self.device.get_ui_state.side_effect = [("ProgressBar", []), self.ready, self.ready]
        result = await self.agent.run(Case("load", "ready"))
        self.assertEqual(result.status, "pass", result.reason)
        self.assertEqual(base64.b64decode(result.screenshot_b64), image("green"))
        self.sleep.assert_awaited_once_with(0.4)
        self.model.assert_awaited_once()

    async def test_probe_timeout_still_refreshes_and_verifies(self):
        self.device.get_ui_state.side_effect = [("ProgressBar", []), self.ready]
        with patch("core.test_agent.asyncio.wait_for", side_effect=self.timeout_probe):
            result = await self.agent.run(Case("load", "ready"))
        self.assertEqual(result.status, "pass", result.reason)
        self.assertEqual(self.device.screenshot.await_count, 2)
        self.sleep.assert_awaited_once_with(0.4)
        self.verify.assert_awaited_once()

    async def timeout_probe(self, coro, timeout):
        coro.close()
        self.assertEqual(timeout, 1.6)
        raise asyncio.TimeoutError()

    async def test_persistent_loading_is_bounded(self):
        self.device.get_ui_state.return_value = ("ProgressBar", self.ready[1])
        result = await self.agent.run(Case("load", "ready"))
        self.assertEqual(result.status, "pass", result.reason)
        self.assertEqual(self.device.screenshot.await_count, 2)
        self.assertEqual(self.device.get_ui_state.await_count, 3)
        self.assertLessEqual(sum(c.args[0] for c in self.sleep.await_args_list), 2.001)

    async def test_read_only_tools_keep_fresh_observations_without_settle(self):
        self.model.side_effect = [reply("remember", key="item", value="A"),
                                  reply("wait", seconds=2), reply(status="pass")]
        result = await self.agent.run(Case("observe", "ready"))
        self.assertEqual(result.status, "pass", result.reason)
        self.assertEqual(self.device.screenshot.await_count, 3)
        self.sleep.assert_awaited_once_with(2)

    def test_mixed_actions_keep_device_delays(self):
        self.assertEqual(_settle_delay(["search_knowledge", "request_screenshot"], 1), 0)
        self.assertEqual(_settle_delay(["remember", "tap"], 1), 0.9)
        self.assertEqual(_settle_delay(["wait", "start_app"], 1), 2.5)
        self.assertEqual(_settle_delay(["scroll", "read_source"], 1), 0.3)
        self.assertEqual(_settle_delay(["unknown"], 1), 1)
        self.assertEqual(_settle_delay(["tap"], 0), 0)
