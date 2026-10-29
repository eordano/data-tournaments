"""Run with the packaged Hermes Python; HERMES_COMPACTION_MODULE selects a patched module."""

import importlib.util, sys, unittest, copy, os
import agent.context_compressor as installed

spec = importlib.util.spec_from_file_location(
    "agent.campaign_context_compressor",
    os.environ.get("HERMES_COMPACTION_MODULE", installed.__file__),
)
m = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = m
spec.loader.exec_module(m)


class Tests(unittest.TestCase):
    def make(self, correction=False):
        c = m.ContextCompressor(
            model="local", config_context_length=65536, quiet_mode=True
        )
        c.compression_count = 1
        msgs = [
            {"role": "system", "content": "Keep security boundaries."},
            {
                "role": "user",
                "content": "Investigate issue; produce required JSON report.",
            },
        ]
        for i in range(40):
            if correction and i == 15:
                msgs.append(
                    {
                        "role": "user",
                        "content": "Correction: investigate only; do not change code.",
                    }
                )
            msgs.extend(
                [
                    {
                        "role": "assistant",
                        "content": "Read next file",
                        "tool_calls": [
                            {
                                "id": f"t{i}",
                                "type": "function",
                                "function": {"name": "read_file", "arguments": "{}"},
                            }
                        ],
                    },
                    {
                        "role": "tool",
                        "tool_call_id": f"t{i}",
                        "content": "source evidence " * 500,
                    },
                ]
            )
        return c, msgs

    def compact(self, c, msgs):
        start, end = c._compress_window(msgs)
        self.assertLess(len(msgs) - end, 25)
        scan = c._scan_window_handoffs(msgs, start, end, msgs[start:end])
        c._summary_has_user_turn = True
        result = c._assemble_compressed(
            msgs, start, end, scan, "Earlier source evidence retained as summary."
        )
        return c._finalize_compressed(
            result, msgs, len(msgs), bool(c._spared_pending_tool_round(msgs))
        )

    def check_pairs(self, msgs):
        calls = {t["id"] for x in msgs for t in x.get("tool_calls", [])}
        results = {x["tool_call_id"] for x in msgs if x.get("role") == "tool"}
        self.assertEqual(calls, results)

    def test_task_and_pairs(self):
        c, msgs = self.make()
        out = self.compact(c, copy.deepcopy(msgs))
        self.assertTrue(
            any("produce required JSON report." in str(x.get("content")) for x in out)
        )
        self.check_pairs(out)
        self.assertTrue(out[0]["content"].startswith("Keep security boundaries."))

    def test_latest_correction(self):
        c, msgs = self.make(True)
        out = self.compact(c, copy.deepcopy(msgs))
        self.assertTrue(
            any(
                "Correction: investigate only; do not change code."
                in str(x.get("content"))
                for x in out
            )
        )
        self.check_pairs(out)

    def test_old_tool_commentary_does_not_pin_silent_tool_rounds(self):
        c, msgs = self.make(True)
        # Local models often put text on an early tool call, then emit only
        # tool calls. That old commentary is not a completed user-facing reply.
        for row in msgs[3:]:
            if row.get("role") == "assistant":
                row["content"] = None
        out = self.compact(c, copy.deepcopy(msgs))
        self.check_pairs(out)
        self.assertTrue(any("Correction: investigate only; do not change code."
                            in str(row.get("content")) for row in out))

    def test_completed_assistant_reply_still_anchors_tail(self):
        c, msgs = self.make()
        msgs.insert(2, {"role": "assistant", "content": "Previously delivered findings."})
        for row in msgs[3:]:
            if row.get("role") == "assistant":
                row["content"] = None
        self.assertLess(c._ensure_last_assistant_message_in_tail(msgs, 60, 1), 60)

    def test_completed_turn_keeps_anchor(self):
        c, msgs = self.make()
        msgs.append({"role": "assistant", "content": "Completed findings."})
        self.assertIsNone(c._find_inflight_user_task(msgs))
        self.assertLess(c._ensure_last_user_message_in_tail(msgs, 60, 1), 60)

    def test_repeated_compaction_keeps_one_actionable_task(self):
        c, msgs = self.make()
        task = msgs[1]["content"]
        for cycle in range(3):
            out = self.compact(c, copy.deepcopy(msgs))
            self.assertLess(len(out), 25)
            self.check_pairs(out)
            inflight = c._find_inflight_user_task(out)
            self.assertIsNotNone(inflight)
            self.assertIn(task, str(inflight["content"]))
            self.assertEqual(
                sum(str(row.get("content", "")).count(task) for row in out), 1
            )
            # Continue the same task with fresh tool groups after each replay.
            _, fresh = self.make()
            for row in fresh[2:]:
                for call in row.get("tool_calls", []):
                    call["id"] = f"cycle{cycle}-" + call["id"]
                if "tool_call_id" in row:
                    row["tool_call_id"] = f"cycle{cycle}-" + row["tool_call_id"]
            msgs = out + fresh[2:]

    def test_summary_failure_preserves_task(self):
        c, msgs = self.make()
        original = copy.deepcopy(msgs)
        c._summarize_window = lambda *a, **kw: None
        c.abort_on_summary_failure = True
        out = c.compress(msgs, current_tokens=60000, force=True)
        self.assertTrue(any(x.get("content") == original[1]["content"] for x in out))
        self.check_pairs(out)


unittest.main()
