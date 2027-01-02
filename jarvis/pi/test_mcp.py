"""Tests for the MCP memory server, speaking the protocol to it over stdio. Run: python3 test_mcp.py"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import common
from memory import Memory

HERE = Path(__file__).parent


class McpTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        t0 = common.now_ms() - 3_600_000
        mem = Memory(Path(self.dir.name) / "memory.db")
        mem.add_segments("c1", [{"start_ms": t0, "end_ms": t0 + 4000, "speaker": "me", "lang": "en",
                                 "text": "Ravi, let's move the lab timetable to Thursday"}])
        mem.finalize(t0 + 3_600_000)
        mem.add_fact("Ravi", "Lab meeting moved to Thursday", valid_from_ms=t0)
        mem.close()
        self.proc = subprocess.Popen([sys.executable, str(HERE / "mcp_server.py")], stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, text=True, env={**os.environ, "JARVIS_HOME": self.dir.name})
        self.n = 0

    def tearDown(self):
        self.proc.stdin.close()
        self.proc.wait(timeout=10)
        self.proc.stdout.close()
        self.dir.cleanup()

    def send(self, method, params=None, notify=False):
        msg = {"jsonrpc": "2.0", "method": method, **({"params": params} if params is not None else {})}
        if not notify:
            self.n += 1
            msg["id"] = self.n
        self.proc.stdin.write(json.dumps(msg) + "\n")
        self.proc.stdin.flush()
        return None if notify else json.loads(self.proc.stdout.readline())

    def tool(self, tool_name, **args):
        return self.send("tools/call", {"name": tool_name, "arguments": args})["result"]

    def test_protocol_and_tools(self):
        init = self.send("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                        "clientInfo": {"name": "test", "version": "1"}})
        self.assertEqual(init["result"]["protocolVersion"], "2025-06-18")
        self.send("notifications/initialized", notify=True)          # no reply expected
        names = [t["name"] for t in self.send("tools/list")["result"]["tools"]]
        self.assertEqual(names, ["search_memory", "recent_conversations", "get_conversation", "memory_facts",
                                 "open_promises", "person_page", "list_people", "howto", "reflections", "ideas",
                                 "brag_document", "papers", "lab_log", "remember"])
        self.assertFalse(any("vault" in n for n in names))            # the vault never reaches a model
        found = self.tool("search_memory", query="lab timetable")["content"][0]["text"]
        self.assertIn("you · conversation 1: Ravi, let's move", found)
        self.assertIn("Ravi, let's move", self.tool("get_conversation", id=1)["content"][0]["text"])
        self.assertIn("Lab meeting moved", self.tool("memory_facts", query="Ravi")["content"][0]["text"])
        self.assertEqual(self.tool("remember", text="Buy a 27 W supply")["content"][0]["text"], "Saved to memory.")
        self.assertIn("27 W", self.tool("search_memory", query="supply")["content"][0]["text"])
        import brain
        mem = brain.ensure(Memory(Path(self.dir.name) / "memory.db"))
        rid = brain.upsert_entity(mem, "person", "Ravi", role="labmate")
        brain.link(mem, rid, conversation_id=1)
        brain.add_procedure(mem, "Reset the lab DAQ", "Power off, hold reset, reload config")
        mem.close()
        page = self.tool("person_page", name="ravi")["content"][0]["text"]
        self.assertIn("person: Ravi (labmate)", page)
        self.assertIn("Lab meeting moved", page)                  # a fact naming him
        self.assertIn("hold reset", self.tool("howto", topic="DAQ reset")["content"][0]["text"])
        import life
        import papers
        mem = papers.ensure(life.ensure(Memory(Path(self.dir.name) / "memory.db")))
        papers.store(mem, {"doi": "10.1/x", "title": "Lidar drift", "authors": [{"family": "Rao", "given": "Anu"}],
                           "year": 2026, "venue": "IEEE RA-L"})
        life.lab_entry(mem, "Drift 4 cm with EKF")
        mem.close()
        self.assertIn("[rao2026lidar] (to read) A. Rao, \u201cLidar drift,\u201d IEEE RA-L, 2026. doi: 10.1/x.",
                      self.tool("papers", query="lidar")["content"][0]["text"])
        self.assertIn("Drift 4 cm with EKF", self.tool("lab_log")["content"][0]["text"])
        self.assertTrue(self.tool("nope")["isError"])
        self.assertEqual(self.send("bogus/method")["error"]["code"], -32601)


if __name__ == "__main__":
    unittest.main(verbosity=1)
