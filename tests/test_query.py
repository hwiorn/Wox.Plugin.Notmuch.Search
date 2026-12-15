import json
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from wox_plugin import ActionContext, Context, PluginInitParams, Query

from src.main import NotmuchSearchPlugin


class TestNotmuchSearchPlugin(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.plugin = NotmuchSearchPlugin()
        self.api = MagicMock()
        self.api.notify = AsyncMock()
        self.api.log = AsyncMock()
        settings = {
            "notmuch_path": "/usr/local/bin/notmuch",
            "wkhtmltopdf_path": "/usr/local/bin/wkhtmltopdf",
            "profiles": json.dumps([{"profile": "Default", "notmuch-config": "~/.notmuch-config"}]),
        }
        self.api.get_setting = AsyncMock(side_effect=lambda _ctx, key: settings.get(key, ""))
        self.api.on_setting_changed = AsyncMock()
        with (
            patch("src.main.os.path.isfile", return_value=True),
            patch("src.main.os.access", return_value=True),
        ):
            await self.plugin.init(Context.new(), PluginInitParams(api=self.api, plugin_directory="/tmp"))

    async def test_query_and_actions_wox_0_0_97_compatible(self) -> None:
        search_stdout = "thread:0000000000000001  2026-12-01 [1/1] Alice; Project Update; (inbox unread)\n"
        show_stdout = "Subject: Project Update\nFrom: Alice\n\nHello team, here is the update."

        def fake_run(cmd: list[str], **kwargs: object) -> MagicMock:
            if "search" in cmd:
                return MagicMock(returncode=0, stdout=search_stdout, stderr="")
            if "show" in cmd:
                return MagicMock(returncode=0, stdout=show_stdout, stderr="")
            return MagicMock(returncode=0, stdout="", stderr="")

        query = MagicMock(spec=Query)
        query.search = "update"

        with (
            patch("src.main.os.path.exists", return_value=True),
            patch("src.main.subprocess.run", side_effect=fake_run),
        ):
            results = await self.plugin.query(Context.new(), query)

        self.assertEqual(len(results), 1)
        result = results[0]
        self.assertEqual(result.title, "[Default] Project Update")
        self.assertEqual(len(result.actions), 3)
        for action in result.actions:
            self.assertEqual(action.context_data.get("thread_id"), "thread:0000000000000001")
            self.assertEqual(action.context_data.get("subject"), "Project Update")

        ctx = Context.new()
        action_ctx = ActionContext(result_id="", result_action_id="", context_data=result.actions[1].context_data)
        with (
            patch("src.main.platform.system", return_value="Darwin"),
            patch("src.main.subprocess.run") as mock_clip,
        ):
            await self.plugin.copy_path_action(ctx, action_ctx)
            mock_clip.assert_called_once_with(["pbcopy"], input=b"thread:0000000000000001", check=True)
        self.api.notify.assert_awaited()


if __name__ == "__main__":
    unittest.main()
