"""Weixin 4.2.x compatibility: signature-located gate, search refresh, session rows, posted clicks."""
import importlib.util
from pathlib import Path
import struct
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(ROOT))
spec = importlib.util.spec_from_file_location("control_send_42", ROOT / "try_control_send.py")
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
import try_control_send_media as media  # noqa: E402


PATTERNS = ("ValuePattern", "InvokePattern", "SelectionItemPattern", "LegacyIAccessiblePattern")
FAKE_AUTO = SimpleNamespace(PatternId=SimpleNamespace(**{kind: kind for kind in PATTERNS}),
                            AccessibleSelection=SimpleNamespace(TakeFocus=1, TakeSelection=2))


def fake_dll(gates):
    """Minimal PE with one executable section holding one comparison/setter chain per gate RVA."""
    text_va, text_raw, size = 0x1000, 0x200, 0x400
    code = bytearray(size)
    for index, gate in enumerate(gates):
        site, setter = 0x40 * index, 0x300 + 0x10 * index
        code[site:site + 11] = b"\xba\x65\x6e\x61\x62" + b"\x81\xf1\x6c\x65\x00\x00"
        code[site + 11:site + 16] = b"\xe8" + struct.pack("<i", setter - (site + 16))
        code[setter:setter + 7] = b"\x88\x0d" + struct.pack("<i", gate - (text_va + setter + 6)) + b"\xc3"
    header = bytearray(text_raw)
    struct.pack_into("<I", header, 0x3C, 0x40)
    header[0x40:0x44] = b"PE\0\0"
    struct.pack_into("<HH", header, 0x44, 0x8664, 1)
    struct.pack_into("<H", header, 0x54, 0)
    struct.pack_into("<8sIIIIIIHHI", header, 0x58, b".text", size, text_va, size, text_raw, 0, 0, 0, 0, 0x60000020)
    return bytes(header) + bytes(code)


class Control:
    def __init__(self, providers=None):
        self.providers = providers or {}
        self.Name, self.AutomationId, self.ClassName = "", "", "fixture"
        self.ControlTypeName, self.IsEnabled = "ListItemControl", True

    def GetPattern(self, kind):
        return self.providers.get(kind)


class GateLocatorTests(unittest.TestCase):
    def test_unique_setter_chain_yields_gate(self):
        self.assertEqual(module.locate_gate_rva(fake_dll([0xB61A538])), 0xB61A538)

    def test_missing_or_conflicting_chains_are_rejected(self):
        self.assertIsNone(module.locate_gate_rva(fake_dll([])))
        self.assertIsNone(module.locate_gate_rva(fake_dll([0x3000, 0x4000])))
        self.assertIsNone(module.locate_gate_rva(b"MZ" + bytes(0x100)))

    def test_repeated_chains_to_the_same_gate_are_accepted(self):
        self.assertEqual(module.locate_gate_rva(fake_dll([0x3000, 0x3000])), 0x3000)


class NavigationTests(unittest.TestCase):
    def test_destroyed_search_result_is_refreshed_before_next_provider(self):
        dismissed = Control({"SelectionItemPattern": mock.Mock()})
        opened = mock.Mock(side_effect=[None, "chat"])
        legacy = mock.Mock(DefaultAction="双击")
        fresh = Control({"LegacyIAccessiblePattern": legacy})
        refresh = mock.Mock(return_value=fresh)
        with mock.patch.dict(sys.modules, {"uiautomation": FAKE_AUTO}):
            result = module.navigate(dismissed, opened, "fixture", timeout=0, refresh=refresh)
        self.assertEqual(result, "chat")
        legacy.DoDefaultAction.assert_called_once()

    def test_session_rows_never_use_the_double_click_default_action(self):
        legacy = mock.Mock(DefaultAction="双击")
        row = Control({"SelectionItemPattern": mock.Mock(), "InvokePattern": mock.Mock(),
                       "LegacyIAccessiblePattern": legacy})
        with mock.patch.dict(sys.modules, {"uiautomation": FAKE_AUTO}):
            with self.assertRaises(module.AccessError):
                module.navigate(row, lambda: None, "fixture", timeout=0, providers=module.SESSION_ROW_PROVIDERS)
        legacy.DoDefaultAction.assert_not_called()
        legacy.Select.assert_not_called()

    def test_lost_refresh_stops_without_acting(self):
        refresh = mock.Mock(return_value=None)
        with mock.patch.dict(sys.modules, {"uiautomation": FAKE_AUTO}):
            with self.assertRaises(module.AccessError):
                module.navigate(Control({"SelectionItemPattern": mock.Mock()}), lambda: None, "fixture",
                                timeout=0, refresh=refresh)
        refresh.assert_called_once()


class Value:
    IsReadOnly = False

    def __init__(self):
        self.Value = ""

    def SetValue(self, value, waitTime=0):
        self.Value = value
        return True


class PostedSendTests(unittest.TestCase):
    def send(self, invoke_sends):
        value, button, audit = Value(), Control(), {}
        db = mock.Mock()
        sent = {"sort_seq": 2, "local_id": 2, "create_time": 200, "type": "文本", "content": "test",
                "sender_id": 1, "is_outgoing": True}
        db.get_messages.side_effect = [[], [sent]]

        def invoke(control):
            if invoke_sends:
                value.Value = ""
            return True
        with tempfile.TemporaryDirectory() as directory, \
                mock.patch.object(module, "invoke", side_effect=invoke), \
                mock.patch.object(module, "post_click") as posted, \
                mock.patch.object(module, "INVOKE_SETTLE_SECONDS", 0), \
                mock.patch.object(module, "freshness", return_value={"wal_merge_failed": []}), \
                mock.patch.object(module.time, "time", return_value=200):
            module.send_once(db, "fixture", value, button, "test", audit, Path(directory) / "receipt.json",
                             "fingerprint", timeout=0)
        return audit, posted

    def test_effective_invoke_is_not_followed_by_a_click(self):
        audit, posted = self.send(invoke_sends=True)
        posted.assert_not_called()
        self.assertEqual(audit["send_action"], "invoke_pattern")
        self.assertTrue(audit["local_outgoing_confirmed"])

    def test_ignored_invoke_gets_exactly_one_posted_click(self):
        audit, posted = self.send(invoke_sends=False)
        posted.assert_called_once()
        self.assertEqual(audit["send_action"], "posted_click_after_ineffective_invoke")
        self.assertTrue(audit["local_outgoing_confirmed"])

    def test_posted_click_targets_control_window_without_real_input(self):
        control = Control()
        control.IsOffscreen, control.ProcessId = False, 7
        control.BoundingRectangle = SimpleNamespace(left=100, top=200, right=140, bottom=220)
        control.GetTopLevelControl = lambda: SimpleNamespace(NativeWindowHandle=11)
        control.Click = mock.Mock()
        gui = SimpleNamespace(ScreenToClient=lambda hwnd, point: (point[0] - 50, point[1] - 60),
                              ChildWindowFromPointEx=lambda hwnd, point, flags: 0, PostMessage=mock.Mock())
        con = SimpleNamespace(WM_MOUSEMOVE=0x200, WM_LBUTTONDOWN=0x201, WM_LBUTTONUP=0x202, MK_LBUTTON=1)
        api = SimpleNamespace(MAKELONG=lambda low, high: (high << 16) | low)
        process = SimpleNamespace(GetWindowThreadProcessId=lambda hwnd: (1, 7))
        audit = {}
        with mock.patch.dict(sys.modules, {"win32gui": gui, "win32con": con, "win32api": api,
                                           "win32process": process}), \
                mock.patch.object(module.time, "sleep"):
            module.post_click(control, audit)
        messages = [call.args for call in gui.PostMessage.call_args_list]
        self.assertEqual([message[1] for message in messages], [0x200, 0x201, 0x202])
        self.assertTrue(all(message[0] == 11 and message[3] == (150 << 16) | 70 for message in messages))
        control.Click.assert_not_called()
        self.assertTrue(audit["posted_window_messages"])

    def test_posted_click_refuses_foreign_window(self):
        control = Control()
        control.IsOffscreen, control.ProcessId = False, 7
        control.BoundingRectangle = SimpleNamespace(left=0, top=0, right=10, bottom=10)
        control.GetTopLevelControl = lambda: SimpleNamespace(NativeWindowHandle=11)
        process = SimpleNamespace(GetWindowThreadProcessId=lambda hwnd: (1, 8))
        with mock.patch.dict(sys.modules, {"win32gui": SimpleNamespace(), "win32con": SimpleNamespace(),
                                           "win32api": SimpleNamespace(), "win32process": process}):
            with self.assertRaises(module.AccessError):
                module.post_click(control, {})


class MediaDialogTests(unittest.TestCase):
    def test_dialog_button_is_pressed_by_command_message_without_input(self):
        dialog = SimpleNamespace(NativeWindowHandle=21)
        gui = SimpleNamespace(GetDlgItem=lambda hwnd, command: 30 + command, PostMessage=mock.Mock())
        con = SimpleNamespace(WM_COMMAND=0x111, BN_CLICKED=0)
        api = SimpleNamespace(MAKELONG=lambda low, high: (high << 16) | low)
        audit = {}
        with mock.patch.dict(sys.modules, {"win32gui": gui, "win32con": con, "win32api": api,
                                           "uiautomation": SimpleNamespace()}), \
                mock.patch.object(media, "click_control") as click:
            media.press_dialog_button(dialog, 1, audit, allow_control_input=False)
        gui.PostMessage.assert_called_once_with(21, 0x111, 1, 31)
        click.assert_not_called()
        self.assertTrue(audit["posted_window_messages"])


class SmallFixTests(unittest.TestCase):
    def test_pid_argument_accepts_number_or_auto(self):
        self.assertEqual(module.pid_argument("42"), 42)
        self.assertEqual(module.pid_argument("auto"), "auto")
        with self.assertRaises(Exception):
            module.pid_argument("main")

    def test_auto_pid_requires_a_unique_weixin_dll_process(self):
        audit = {}
        clients = [{"pid": 1, "main": False}, {"pid": 2, "main": True}, {"pid": 3, "main": None}]
        with mock.patch.object(module, "running_clients", return_value=clients):
            self.assertEqual(module.resolve_pid("auto", audit), 2)
        self.assertEqual(audit["pid_source"], "auto_weixin_dll")
        self.assertEqual(module.resolve_pid(7, {}), 7)
        for clients in ([], [{"pid": 1, "main": True}, {"pid": 2, "main": True}]):
            with mock.patch.object(module, "running_clients", return_value=clients):
                with self.assertRaises(module.AccessError):
                    module.resolve_pid("auto", {})

    def test_history_redaction_matches_export_rules(self):
        from wechat_local import cli, review
        row = {"create_time": 0, "type": "文本", "content": "call 13812345678 or a.b@example.com",
               "card": {"title": "id 110101199003070011"}}
        safe = cli.readable(row, redact=True)
        self.assertEqual(safe["content"], "call [number] or [email]")
        self.assertEqual(safe["card"]["title"], "id [number]")
        self.assertIn("13812345678", row["content"])
        self.assertEqual(cli.readable(row)["content"], row["content"])
        self.assertEqual(review.redact(None), None)

    def test_readable_time_is_added_without_replacing_unix_seconds(self):
        from wechat_local import cli
        row = cli.readable({"create_time": 1796206111, "content": "x"})
        self.assertEqual(row["create_time"], 1796206111)
        self.assertRegex(row["create_time_text"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}$")
        self.assertIsNone(cli.local_time(None))


if __name__ == "__main__":
    unittest.main()
