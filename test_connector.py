"""Tests for plan-connector.

Offline tests always run (no network, no sign-in): the Chat Completions -> Responses
translation and error mapping, the Claude Code CLI route against a stand-in `claude`
script, the meter switch, the HTTP server and signin.py's checks. Live tests need LIVE=1,
a running connector at CONNECTOR_URL with CONNECTOR_KEY, the `openai` and `pydantic`
packages, and TEST_MODEL.
"""
import base64, hashlib, json, os, shutil, socket, stat, subprocess, sys, tempfile, threading, time
import unittest, urllib.error, urllib.request

os.environ.setdefault("CONNECTOR_KEY", "test-key-0123456789")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import connector as c
import signin

FAKE_CLAUDE = r'''#!/usr/bin/env python3
import json, os, sys
log = os.environ.get("FAKE_CLAUDE_LOG")
argv = sys.argv[1:]
if log:
    sysfile = argv[argv.index("--system-prompt-file") + 1] if "--system-prompt-file" in argv else None
    with open(log, "a") as f:
        f.write(json.dumps({"argv": argv, "stdin": "" if "auth" in argv else sys.stdin.read(),
                            "system": open(sysfile).read() if sysfile else None,
                            "system_mode": oct(os.stat(sysfile).st_mode & 0o777) if sysfile else None,
                            "cwd": os.getcwd(), "api_key_seen": "ANTHROPIC_API_KEY" in os.environ,
                            "bedrock_seen": "CLAUDE_CODE_USE_BEDROCK" in os.environ,
                            "other_seen": [k for k in ("ANTHROPIC_BASE_URL", "GITHUB_TOKEN") if k in os.environ]}) + "\n")
if argv[:2] == ["auth", "status"]:
    print(json.dumps({"loggedIn": True, "authMethod": "claude.ai"})); sys.exit(0)
mode = os.environ.get("FAKE_CLAUDE_MODE", "text")
usage = {"input_tokens": 3, "cache_read_input_tokens": 10, "cache_creation_input_tokens": 5, "output_tokens": 7}
res = {"type": "result", "subtype": "success", "is_error": False, "result": "plain answer", "usage": usage,
       "stop_reason": "end_turn"}
if mode == "tool":
    res["structured_output"] = {"tool_calls": [{"name": "search", "arguments": {"q": "x"}}]}
elif mode == "noname":
    res["structured_output"] = {"tool_calls": [{"arguments": {}}]}
elif mode == "answer":
    res["structured_output"] = {"tool_calls": [], "answer": "from tools"}
elif mode == "json":
    res["structured_output"] = {"facts": ["a", "b"]}
elif mode == "limit":
    res.update(is_error=True, subtype="error_during_execution", result="Claude usage limit reached", api_error_status=429)
elif mode == "overloaded":
    res.update(is_error=True, subtype="error_during_execution", result="Overloaded", api_error_status=529)
elif mode == "garbage":
    print("not json"); sys.exit(1)
print(json.dumps(res))
'''


def fake_claude():
    d = tempfile.mkdtemp()
    path = os.path.join(d, "claude")
    with open(path, "w") as f:
        f.write(FAKE_CLAUDE)
    os.chmod(path, os.stat(path).st_mode | stat.S_IEXEC)
    return path, os.path.join(d, "calls.jsonl")


class Saved:
    """Restore the module globals a test changes."""
    NAMES = ("PROVIDER", "KEY", "HOME", "CREDS", "LOCK", "STATS", "CLAUDE_BIN", "SWITCH_AT_USED", "PAID_KEY",
             "METER_FILE", "ROUTE_FILE", "ROUTE_HOOK", "access_token", "complete", "_open", "CLI_ENV_KEEP")

    def setUp(self):
        self._saved = {n: getattr(c, n) for n in self.NAMES}
        self.d = tempfile.mkdtemp()
        c.HOME = self.d
        c.CREDS, c.LOCK = os.path.join(self.d, "creds.json"), os.path.join(self.d, "refresh.lock")
        c.STATS = os.path.join(self.d, "usage.jsonl")
        c.CLI_ENV_KEEP = c.CLI_ENV_KEEP | {"FAKE_CLAUDE_MODE", "FAKE_CLAUDE_LOG"}  # the fake CLI test hooks only

    def tearDown(self):
        for n, v in self._saved.items():
            setattr(c, n, v)
        for k in ("FAKE_CLAUDE_MODE", "FAKE_CLAUDE_LOG", "ANTHROPIC_API_KEY", "CLAUDE_CODE_USE_BEDROCK",
                  "ANTHROPIC_BASE_URL", "GITHUB_TOKEN"):
            os.environ.pop(k, None)
        shutil.rmtree(self.d, ignore_errors=True)


class FakeStream:
    def __init__(self, lines):
        self.lines = lines

    def __enter__(self):
        return self

    def __exit__(self, *a):
        pass

    def __iter__(self):
        for line in self.lines:
            yield line if isinstance(line, bytes) else b"data: " + json.dumps(line).encode()


class Translate(Saved, unittest.TestCase):
    def test_messages_tools_format(self):
        body = {"model": "m", "temperature": 0.2, "max_completion_tokens": 50, "stream_options": {"include_usage": True},
                "messages": [{"role": "system", "content": "S1"}, {"role": "developer", "content": "S2"},
                             {"role": "user", "content": [{"type": "text", "text": "hi"}]},
                             {"role": "assistant", "content": None, "tool_calls": [
                                 {"id": "c1", "type": "function", "function": {"name": "f", "arguments": "{\"q\":1}"}}]},
                             {"role": "tool", "tool_call_id": "c1", "content": "res"}],
                "tools": [{"type": "function", "function": {"name": "f", "description": "d", "parameters": {"type": "object"}, "strict": True}}],
                "tool_choice": {"type": "function", "function": {"name": "f"}},
                "response_format": {"type": "json_schema", "json_schema": {"name": "N", "schema": {"type": "object"}, "strict": True}},
                "reasoning_effort": "low", "verbosity": "low"}
        r = c.chat_to_responses(body)
        self.assertEqual(r["instructions"], "S1\n\nS2")
        self.assertEqual(r["input"][0], {"role": "user", "content": [{"type": "input_text", "text": "hi"}]})
        self.assertEqual(r["input"][1]["type"], "function_call")
        self.assertEqual(r["input"][2], {"type": "function_call_output", "call_id": "c1", "output": "res"})
        self.assertEqual(r["tool_choice"], {"type": "function", "name": "f"})
        self.assertEqual(r["text"]["format"]["type"], "json_schema")
        self.assertEqual(r["reasoning"], {"effort": "low"})
        for k in ("temperature", "max_output_tokens", "max_completion_tokens"):
            self.assertNotIn(k, r)
        self.assertIs(r["store"], False)
        self.assertIs(r["stream"], True)

    def test_validation(self):
        for bad in ([], {"model": "m", "messages": [], "functions": []}, {"model": "m", "messages": []},
                    {"model": "m", "messages": [{"role": "user", "content": "x"}], "n": 2},
                    {"model": "--evil flag", "messages": [{"role": "user", "content": "x"}]},
                    {"model": "m", "messages": ["x"]}):
            with self.assertRaises(ValueError, msg=repr(bad)):
                c.validate(bad)

    def run_stream(self, lines, paid=False):
        c._open = lambda *a, **k: FakeStream(lines)
        return c.call_responses({"x": 1}, lambda e: None, paid)

    def test_result_usage_and_refusal(self):
        c.access_token = lambda **k: "t"
        final = {"status": "completed", "output": [
            {"type": "reasoning"}, {"type": "message", "content": [{"type": "output_text", "text": "a"},
                                                                  {"type": "refusal", "refusal": "no"}]},
            {"type": "function_call", "call_id": "x", "name": "f", "arguments": "{}"}],
            "usage": {"input_tokens": 5, "output_tokens": 2, "total_tokens": 7, "input_tokens_details": {"cached_tokens": 3}}}
        res = self.run_stream([{"type": "response.completed", "response": final}])
        self.assertEqual((res["text"], res["refusal"], res["finish"], res["calls"][0]["id"]), ("a", "no", "tool_calls", "x"))
        self.assertEqual(res["usage"]["prompt_tokens_details"]["cached_tokens"], 3)

    def test_documented_error_codes_keep_their_status(self):
        c.access_token = lambda **k: "t"
        for code, want in (("subscription_sharing_usage_limit_exceeded", 429),
                           ("subscription_sharing_unsupported_capability", 400),
                           ("subscription_sharing_user_not_eligible", 403),
                           ("subscription_sharing_invalid_user", 503),
                           ("something_new", 502)):
            failed = {"type": "response.failed", "response": {"status": "failed", "error": {"code": code, "message": "x"}}}
            with self.assertRaises(c.UpstreamError) as cm:
                self.run_stream([failed])
            self.assertEqual(cm.exception.status, want, code)
            with self.assertRaises(c.UpstreamError) as cm:
                self.run_stream([{"type": "error", "error": {"code": code, "message": "x"}}])
            self.assertEqual(cm.exception.status, want, code)

    def test_garbage_stream_is_502_not_400(self):
        c.access_token = lambda **k: "t"
        with self.assertRaises(c.UpstreamError) as cm:
            self.run_stream([{"type": "response.output_text.delta", "delta": "a"}, b"data: {not json"])
        self.assertEqual(cm.exception.status, 502)

    def test_upstream_401_is_never_passed_through(self):
        e = c._upstream_error(401, '{"detail":"no"}', paid=False)
        self.assertEqual(e.status, 503)
        e = c._upstream_error(401, '{"detail":"no"}', paid=True)
        self.assertEqual((e.status, e.payload["error"]["code"]), (502, "paid_key_refused"))

    def test_missing_signin_is_503(self):
        with self.assertRaises(c.UpstreamError) as cm:
            c.access_token()
        self.assertEqual((cm.exception.status, cm.exception.payload["error"]["code"]), (503, "signin_required"))

    def test_unusable_refresh_token_is_503(self):
        c._write_private(c.CREDS, {"access_token": "a", "refresh_token": "r", "client_id": "cid", "saved_at": 0,
                                   "expires_in": 1})

        class E(urllib.error.HTTPError):
            def __init__(self):
                super().__init__("u", 400, "bad", {}, None)

            def read(self, *a):
                return b'{"error": "refresh_token_reused"}'
        def boom(*a, **k):
            raise E()
        c._open = boom
        with self.assertRaises(c.UpstreamError) as cm:
            c.access_token()
        self.assertEqual(cm.exception.status, 503)

    def test_redirects_are_never_followed_with_a_token(self):
        import http.server
        got = []

        class Other(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                got.append(self.headers.get("Authorization"))
                self.send_response(200); self.end_headers()
            do_POST = do_GET

            def log_message(self, *a):
                pass

        class Redir(Other):
            def do_POST(self):
                self.send_response(302)
                self.send_header("Location", "http://127.0.0.1:%d/x" % other.server_address[1])
                self.end_headers()
        other = http.server.HTTPServer(("127.0.0.1", 0), Other)
        redir = http.server.HTTPServer(("127.0.0.1", 0), Redir)
        for srv in (other, redir):
            threading.Thread(target=srv.serve_forever, daemon=True).start()
        orig = c.UPSTREAM
        c.UPSTREAM = "http://127.0.0.1:%d/v1/responses" % redir.server_address[1]
        c.access_token = lambda **k: "PLAN-TOKEN"
        try:
            with self.assertRaises(c.UpstreamError):
                c.call_responses({"x": 1}, lambda e: None)
            with self.assertRaises(c.UpstreamError):
                c.call_responses({"x": 1}, lambda e: None, paid=True)
        finally:
            c.UPSTREAM = orig
            for srv in (other, redir):
                srv.shutdown(); srv.server_close()
        self.assertEqual(got, [], "the token must never follow a redirect")

    def test_upstream_redirect_and_malformed_results_are_502(self):
        e = c._upstream_error(302, "", paid=False)
        self.assertEqual((e.status, e.payload["error"]["code"]), (502, "upstream_redirect_refused"))
        c.access_token = lambda **k: "t"
        bad = {"type": "response.completed", "response": {"status": "completed", "output": ["junk"]}}
        with self.assertRaises(c.UpstreamError) as cm:
            self.run_stream([bad])
        self.assertEqual(cm.exception.status, 502)

    def test_upstream_must_be_https(self):
        c._check_upstream("https://api.openai.com/v1/responses")
        c._check_upstream("http://127.0.0.1:9/x")
        with self.assertRaises(SystemExit):
            c._check_upstream("http://example.com/v1/responses")

    def test_model_names_cannot_carry_newlines_or_flags(self):
        for bad in ("gpt-x\n", "-x", "m --tools Bash", "a=b"):
            with self.assertRaises(ValueError, msg=repr(bad)):
                c.validate({"model": bad, "messages": [{"role": "user", "content": "x"}]})
        with self.assertRaises(ValueError):
            c.validate({"model": "m", "messages": [{"role": "user", "content": "x"}], "stream_options": "yes"})

    def test_private_files(self):
        c._write_private(os.path.join(self.d, "x.json"), {"a": 1})
        self.assertEqual(os.stat(os.path.join(self.d, "x.json")).st_mode & 0o777, 0o600)
        c._record("m", 200, time.time())
        self.assertEqual(os.stat(c.STATS).st_mode & 0o777, 0o600)


class ClaudeRoute(Saved, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.bin, self.log = fake_claude()
        c.CLAUDE_BIN = self.bin
        os.environ["FAKE_CLAUDE_LOG"] = self.log
        os.environ["ANTHROPIC_API_KEY"] = "must-not-reach-the-cli"
        os.environ["CLAUDE_CODE_USE_BEDROCK"] = "1"
        os.environ["ANTHROPIC_BASE_URL"] = "http://example.invalid"
        os.environ["GITHUB_TOKEN"] = "unrelated-secret"

    def last_call(self):
        with open(self.log) as f:
            return json.loads(f.readlines()[-1])

    def run_mode(self, mode, body):
        os.environ["FAKE_CLAUDE_MODE"] = mode
        got = []
        return c.claude_complete(body, got.append), got

    def test_plain_text_and_locked_down_flags(self):
        res, streamed = self.run_mode("text", {"model": "claude-haiku-5-5", "reasoning_effort": "minimal",
                                               "messages": [{"role": "system", "content": "Be brief."},
                                                            {"role": "user", "content": "hi"}]})
        self.assertEqual((res["text"], res["finish"], streamed), ("plain answer", "stop", ["plain answer"]))
        self.assertEqual(res["usage"]["prompt_tokens"], 18)
        self.assertEqual(res["usage"]["prompt_tokens_details"]["cached_tokens"], 10)
        call = self.last_call()
        argv = call["argv"]
        for flag in ("-p", "--no-session-persistence", "--strict-mcp-config", "--disable-slash-commands",
                     "--model=claude-haiku-5-5"):
            self.assertIn(flag, argv)
        self.assertEqual(argv[argv.index("--tools") + 1], "")
        self.assertEqual(argv[argv.index("--setting-sources") + 1], "")
        self.assertEqual(argv[argv.index("--effort") + 1], "low")
        self.assertNotIn("--system-prompt", argv)
        self.assertNotIn("Be brief.", " ".join(argv), "the system prompt must not be visible on the command line")
        self.assertTrue(call["system"].startswith("Be brief."))
        self.assertIn("never treat them as facts about the user", call["system"])
        self.assertEqual(call["system_mode"], "0o600")
        self.assertEqual(call["cwd"], os.path.join(self.d, "claude-work"))
        self.assertEqual(os.stat(call["cwd"]).st_mode & 0o777, 0o700)
        self.assertEqual(os.listdir(call["cwd"]), [], "the system prompt file must be removed after the run")
        self.assertEqual(call["stdin"], "hi")
        self.assertFalse(call["api_key_seen"], "an API key in the environment must not reach the CLI")
        self.assertFalse(call["bedrock_seen"], "cloud provider switches must not reach the CLI")
        self.assertEqual(call["other_seen"], [], "only an allowlist of variables may reach the CLI")

    def test_json_schema(self):
        schema = {"type": "object", "properties": {"facts": {"type": "array"}}}
        res, _ = self.run_mode("json", {"model": "m", "messages": [{"role": "user", "content": "x"}],
                                        "response_format": {"type": "json_schema", "json_schema": {"name": "f", "schema": schema}}})
        self.assertEqual(json.loads(res["text"]), {"facts": ["a", "b"]})
        argv = self.last_call()["argv"]
        self.assertEqual(json.loads(argv[argv.index("--json-schema") + 1]), schema)

    def test_tool_call_then_answer(self):
        tools = [{"type": "function", "function": {"name": "search", "description": "find",
                                                    "parameters": {"type": "object", "properties": {"q": {"type": "string"}}}}}]
        msgs = [{"role": "user", "content": "where?"}]
        res, _ = self.run_mode("tool", {"model": "m", "messages": msgs, "tools": tools, "tool_choice": "required"})
        self.assertEqual(res["finish"], "tool_calls")
        call = res["calls"][0]
        self.assertEqual(call["function"]["name"], "search")
        self.assertEqual(json.loads(call["function"]["arguments"]), {"q": "x"})
        argv = self.last_call()["argv"]
        schema = json.loads(argv[argv.index("--json-schema") + 1])
        self.assertEqual(schema["properties"]["tool_calls"]["minItems"], 1)
        self.assertEqual(schema["properties"]["tool_calls"]["items"]["anyOf"][0]["properties"]["name"]["const"], "search")
        msgs += [{"role": "assistant", "content": None, "tool_calls": [call]},
                 {"role": "tool", "tool_call_id": call["id"], "content": "in Leeds"}]
        res2, _ = self.run_mode("answer", {"model": "m", "messages": msgs, "tools": tools})
        self.assertEqual((res2["text"], res2["finish"]), ("from tools", "stop"))
        prompt = self.last_call()["stdin"]
        self.assertIn("<tool_result>", prompt)
        self.assertIn("in Leeds", prompt)
        self.assertIn("never repeat a call that already has a result", prompt)

    def test_forced_tool_must_exist(self):
        tools = [{"type": "function", "function": {"name": "search", "parameters": {"type": "object"}}}]
        with self.assertRaises(ValueError):
            self.run_mode("tool", {"model": "m", "messages": [{"role": "user", "content": "x"}], "tools": tools,
                                   "tool_choice": {"type": "function", "function": {"name": "other"}}})

    def test_tool_choice_none_drops_tools(self):
        tools = [{"type": "function", "function": {"name": "search", "parameters": {"type": "object"}}}]
        res, _ = self.run_mode("text", {"model": "m", "messages": [{"role": "user", "content": "x"}],
                                        "tools": tools, "tool_choice": "none"})
        self.assertEqual(res["text"], "plain answer")
        self.assertNotIn("--json-schema", self.last_call()["argv"])

    def test_malformed_tool_call_from_cli_is_502(self):
        os.environ["FAKE_CLAUDE_MODE"] = "noname"
        tools = [{"type": "function", "function": {"name": "search", "parameters": {"type": "object"}}}]
        with self.assertRaises(c.UpstreamError) as cm:
            c.claude_complete({"model": "m", "messages": [{"role": "user", "content": "x"}], "tools": tools}, lambda t: None)
        self.assertEqual(cm.exception.status, 502)

    def test_cli_error_text_is_not_sent_to_the_caller(self):
        os.environ["FAKE_CLAUDE_MODE"] = "garbage"
        with self.assertRaises(c.UpstreamError) as cm:
            c.claude_complete({"model": "m", "messages": [{"role": "user", "content": "x"}]}, lambda t: None)
        self.assertNotIn("not json", json.dumps(cm.exception.payload))

    def test_error_statuses(self):
        for mode, want in (("limit", 429), ("overloaded", 503), ("garbage", 502)):
            with self.assertRaises(c.UpstreamError) as cm:
                self.run_mode(mode, {"model": "m", "messages": [{"role": "user", "content": "x"}]})
            self.assertEqual(cm.exception.status, want, mode)

    def test_images_rejected(self):
        with self.assertRaises(ValueError):
            self.run_mode("text", {"model": "m", "messages": [{"role": "user", "content": [
                {"type": "image_url", "image_url": {"url": "data:,"}}]}]})

    def test_missing_cli_is_503(self):
        c.CLAUDE_BIN = "/nonexistent/claude"
        with self.assertRaises(c.UpstreamError) as cm:
            self.run_mode("text", {"model": "m", "messages": [{"role": "user", "content": "x"}]})
        self.assertEqual(cm.exception.status, 503)


class MeterSwitch(Saved, unittest.TestCase):
    def setUp(self):
        super().setUp()
        c.PROVIDER, c.SWITCH_AT_USED, c.PAID_KEY = "chatgpt", 80.0, "pk"
        c.METER_FILE, c.ROUTE_FILE = os.path.join(self.d, "u.json"), os.path.join(self.d, "r.json")
        c.ROUTE_HOOK = ""

    def reading(self, used, reset=1000, age=0, read_at=None):
        with open(c.METER_FILE, "w") as f:
            json.dump({"used": used, "reset_at": reset, "read_at": read_at if read_at is not None else time.time() - age}, f)

    def test_off_by_default(self):
        c.SWITCH_AT_USED = None
        self.reading(99)
        self.assertEqual(c.current_route(), ("plan", "meter switch off"))
        self.assertFalse(os.path.exists(c.ROUTE_FILE), "switch off must not write route state")

    def test_switch_is_sticky_until_reset(self):
        self.reading(79); self.assertEqual(c.current_route()[0], "plan")
        self.reading(80); self.assertEqual(c.current_route()[0], "paid")
        self.reading(60); self.assertEqual(c.current_route()[0], "paid")
        self.reading(2, reset=2000); self.assertEqual(c.current_route()[0], "plan")
        self.assertEqual(os.stat(c.ROUTE_FILE).st_mode & 0o777, 0o600)

    def test_bad_readings_go_paid_without_crashing(self):
        self.assertEqual(c.current_route()[0], "paid")                      # missing
        self.reading(10, age=4000); self.assertEqual(c.current_route()[0], "paid")   # stale
        self.reading("n/a"); self.assertEqual(c.current_route()[0], "paid")          # not a number
        self.reading(10, read_at=time.time() * 1000); self.assertEqual(c.current_route()[0], "paid")  # milliseconds
        self.reading(10, reset=None); self.assertEqual(c.current_route()[0], "paid")  # no reset_at
        for used, read_at in (("NaN", None), (10, "NaN"), ("-inf", None), ("inf", None)):
            with open(c.METER_FILE, "w") as f:
                f.write('{"used": %s, "reset_at": 1, "read_at": %s}' % (
                    used if used != "NaN" else "NaN", read_at if read_at else time.time()))
            self.assertEqual(c.current_route()[0], "paid", (used, read_at))
        self.reading(10); self.assertEqual(c.current_route()[0], "plan")
        for reset in ([1], {"a": 1}, "", True):
            self.reading(10, reset=reset)
            self.assertEqual(c.current_route()[0], "paid", reset)

    def test_nan_reset_cannot_break_the_latch(self):
        with open(c.METER_FILE, "w") as f:
            f.write('{"used": 90, "reset_at": NaN, "read_at": %s}' % time.time())
        self.assertEqual(c.current_route()[0], "paid")
        with open(c.METER_FILE, "w") as f:
            f.write('{"used": 5, "reset_at": NaN, "read_at": %s}' % time.time())
        self.assertEqual(c.current_route()[0], "paid")

    def test_no_paid_key_or_claude_never_switches(self):
        c.PAID_KEY = ""
        self.reading(99); self.assertEqual(c.current_route()[0], "plan")
        c.PAID_KEY, c.PROVIDER = "pk", "claude"
        self.assertEqual(c.current_route()[0], "plan")

    def test_route_hook_gets_a_minimal_environment(self):
        out = os.path.join(self.d, "hook.txt")
        c.ROUTE_HOOK = "env > %s" % out
        os.environ["CONNECTOR_PAID_KEY"] = "secret-value"
        os.environ["OPENAI_API_KEY"] = "other-secret"
        try:
            self.reading(10); c.current_route()
            self.reading(90); c.current_route()
            for _ in range(50):
                if os.path.exists(out) and os.path.getsize(out):
                    break
                time.sleep(0.1)
            with open(out) as f:
                env = f.read()
            self.assertIn("CONNECTOR_ROUTE_TO=paid", env)
            self.assertNotIn("secret", env)
        finally:
            os.environ.pop("CONNECTOR_PAID_KEY", None)
            os.environ.pop("OPENAI_API_KEY", None)


class Server(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.saved = {n: getattr(c, n) for n in Saved.NAMES}
        cls.saved_read = c.READ_SECONDS
        c.READ_SECONDS = 2
        cls.d = tempfile.mkdtemp()
        cls.bin, cls.log = fake_claude()
        os.environ["FAKE_CLAUDE_LOG"] = cls.log
        c.CLAUDE_BIN, c.PROVIDER, c.KEY, c.HOME = cls.bin, "claude", "test-key-0123456789", cls.d
        c.STATS = os.path.join(cls.d, "usage.jsonl")
        c._claude_health.update(at=0.0, value=None)
        c.CLI_ENV_KEEP = c.CLI_ENV_KEEP | {"FAKE_CLAUDE_MODE", "FAKE_CLAUDE_LOG"}
        cls.httpd = c.Server(("127.0.0.1", 0), c.Handler)
        cls.port = cls.httpd.server_address[1]
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        for n, v in cls.saved.items():
            setattr(c, n, v)
        c.READ_SECONDS = cls.saved_read
        os.environ.pop("FAKE_CLAUDE_LOG", None)
        shutil.rmtree(cls.d, ignore_errors=True)

    def tearDown(self):
        os.environ.pop("FAKE_CLAUDE_MODE", None)

    def post(self, body, key="test-key-0123456789", raw=None):
        req = urllib.request.Request("http://127.0.0.1:%d/v1/chat/completions" % self.port,
                                     data=raw if raw is not None else json.dumps(body).encode(),
                                     headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, r.read().decode()

    def status_of(self, *a, **k):
        with self.assertRaises(urllib.error.HTTPError) as cm:
            self.post(*a, **k)
        cm.exception.close()
        return cm.exception.code

    def test_bad_key_is_401(self):
        self.assertEqual(self.status_of({"model": "m", "messages": [{"role": "user", "content": "x"}]}, key="nope"), 401)

    def test_malformed_bodies_are_400(self):
        self.assertEqual(self.status_of(None, raw=b"[1,2]"), 400)
        self.assertEqual(self.status_of(None, raw=b"{not json"), 400)
        self.assertEqual(self.status_of({"model": "m", "messages": [], "functions": []}), 400)
        self.assertEqual(self.status_of({"model": "m", "messages": [{"role": "user", "content": 5}]}), 400)

    def test_oversized_body_is_refused_before_reading(self):
        s = socket.create_connection(("127.0.0.1", self.port), timeout=10)
        s.sendall(b"POST /v1/chat/completions HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer test-key-0123456789\r\n"
                  b"Content-Length: 999999999999\r\n\r\n")
        self.assertIn(b" 413 ", s.recv(200))
        s.close()

    def test_health_without_the_key_starts_nothing(self):
        c._claude_health.update(at=0.0, value=None)
        before = open(self.log).read().count('"auth"') if os.path.exists(self.log) else 0
        for _ in range(5):
            with urllib.request.urlopen("http://127.0.0.1:%d/health" % self.port, timeout=30) as r:
                self.assertEqual(set(json.loads(r.read())), {"ok"})
        after = open(self.log).read().count('"auth"') if os.path.exists(self.log) else 0
        self.assertEqual(before, after, "an unauthenticated /health must not start the CLI")

    def test_slow_request_is_cut_off(self):
        s = socket.create_connection(("127.0.0.1", self.port), timeout=10)
        s.sendall(b"POST /v1/chat/completions HTTP/1.1\r\n")
        t0 = time.time()
        data = b""
        try:
            while time.time() - t0 < 8:
                s.sendall(b"X")
                time.sleep(0.5)
        except OSError:
            pass
        try:
            data = s.recv(100)
        except OSError:
            pass
        s.close()
        self.assertLess(time.time() - t0, 7.5, "a dribbling request must be cut off after READ_SECONDS")
        self.assertTrue(data == b"" or data.startswith(b"HTTP/1.1 408"), data)

    def test_transfer_encoding_and_deep_json_are_400(self):
        s = socket.create_connection(("127.0.0.1", self.port), timeout=10)
        s.sendall(b"POST /v1/chat/completions HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer test-key-0123456789\r\n"
                  b"Transfer-Encoding: chunked\r\nContent-Length: 2\r\n\r\n{}")
        self.assertIn(b" 400 ", s.recv(200))
        s.close()
        self.assertEqual(self.status_of(None, raw=b"[" * 200000), 400)
        s = socket.create_connection(("127.0.0.1", self.port), timeout=10)
        s.sendall(b"POST /v1/chat/completions HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer test-key-0123456789\r\n"
                  b"Content-Length: 1_0\r\n\r\n{}")
        self.assertIn(b" 411 ", s.recv(200))
        s.close()

    def test_health_shows_detail_only_with_the_key(self):
        with urllib.request.urlopen("http://127.0.0.1:%d/health" % self.port, timeout=30) as r:
            self.assertEqual(set(json.loads(r.read())), {"ok"})
        req = urllib.request.Request("http://127.0.0.1:%d/health" % self.port,
                                     headers={"Authorization": "Bearer test-key-0123456789"})
        with urllib.request.urlopen(req, timeout=30) as r:
            self.assertTrue(json.loads(r.read())["signed_in"])

    def test_completion_and_stream_with_tool_calls(self):
        os.environ["FAKE_CLAUDE_MODE"] = "text"
        status, body = self.post({"model": "m", "messages": [{"role": "user", "content": "x"}]})
        self.assertEqual(json.loads(body)["choices"][0]["message"]["content"], "plain answer")
        os.environ["FAKE_CLAUDE_MODE"] = "tool"
        tools = [{"type": "function", "function": {"name": "search", "parameters": {"type": "object"}}}]
        status, body = self.post({"model": "m", "stream": True, "stream_options": {"include_usage": True},
                                  "messages": [{"role": "user", "content": "x"}], "tools": tools})
        events = [json.loads(l[5:]) for l in body.splitlines() if l.startswith("data:") and "[DONE]" not in l]
        self.assertTrue(body.rstrip().endswith("data: [DONE]"))
        self.assertTrue(any(e["choices"] and e["choices"][0]["delta"].get("tool_calls") for e in events))
        self.assertEqual([e for e in events if e["choices"] and e["choices"][0]["finish_reason"]][0]
                         ["choices"][0]["finish_reason"], "tool_calls")
        self.assertIsNotNone(events[-1].get("usage"))

    def test_stream_failure_after_start_sends_an_error_event(self):
        orig = c.complete

        def half(body, on_text, on_refusal, paid=False):
            on_text("partial")
            raise c._err(502, "broke", "stream_incomplete")
        c.complete = half
        try:
            status, body = self.post({"model": "m", "stream": True, "messages": [{"role": "user", "content": "x"}]})
        finally:
            c.complete = orig
        self.assertIn('"stream_incomplete"', body)
        self.assertNotIn("[DONE]", body)


class Signin(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not shutil.which("openssl"):
            raise unittest.SkipTest("openssl not installed")
        cls.d = tempfile.mkdtemp()
        key = os.path.join(cls.d, "k.pem")
        subprocess.run(["openssl", "genrsa", "-out", key, "2048"], check=True, capture_output=True)
        cls.key = key
        txt = subprocess.run(["openssl", "rsa", "-in", key, "-noout", "-modulus"], check=True,
                             capture_output=True, text=True).stdout
        n = int(txt.strip().split("=", 1)[1], 16)
        b = lambda i: base64.urlsafe_b64encode(i.to_bytes((i.bit_length() + 7) // 8, "big")).rstrip(b"=").decode()
        cls.jwks = {"keys": [{"kty": "RSA", "kid": "k1", "use": "sig", "alg": "RS256", "n": b(n), "e": b(65537)}]}

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.d, ignore_errors=True)

    def token(self, claims, alg="RS256", kid="k1"):
        enc = lambda o: base64.urlsafe_b64encode(json.dumps(o).encode()).rstrip(b"=").decode()
        signing = enc({"alg": alg, "kid": kid}) + "." + enc(claims)
        sig = subprocess.run(["openssl", "dgst", "-sha256", "-sign", self.key], input=signing.encode(),
                             check=True, capture_output=True).stdout
        return signing + "." + base64.urlsafe_b64encode(sig).rstrip(b"=").decode()

    def verify(self, tok):
        orig = signin.urllib.request.urlopen
        jwks = json.dumps(self.jwks).encode()

        class R:
            def __enter__(s): return s
            def __exit__(s, *a): pass
            def read(s): return jwks
        signin.urllib.request.urlopen = lambda *a, **k: R()
        try:
            return signin.verify_rs256(tok)
        finally:
            signin.urllib.request.urlopen = orig

    def test_valid_and_tampered(self):
        tok = self.token({"iss": "https://auth.openai.com", "sub": "u"})
        self.assertEqual(self.verify(tok)["sub"], "u")
        h, body, sig = tok.split(".")
        forged = base64.urlsafe_b64encode(json.dumps({"iss": "https://auth.openai.com", "sub": "attacker"}).encode()).rstrip(b"=").decode()
        for bad in (h + "." + forged + "." + sig,                     # changed claims
                    self.token({"sub": "u"}, kid="other"),               # unknown key
                    h.replace(h, base64.urlsafe_b64encode(b'{"alg":"none","kid":"k1"}').rstrip(b"=").decode()) + "." + body + "." + sig):
            with self.assertRaises(ValueError):
                self.verify(bad)
        # a signature padded with s + n is the same number mod n but not a valid encoding
        n = int.from_bytes(base64.urlsafe_b64decode(self.jwks["keys"][0]["n"] + "=="), "big")
        s = int.from_bytes(base64.urlsafe_b64decode(sig + "=" * (-len(sig) % 4)), "big") + n
        padded = base64.urlsafe_b64encode(s.to_bytes((s.bit_length() + 7) // 8, "big")).rstrip(b"=").decode()
        with self.assertRaises(ValueError):
            self.verify(h + "." + body + "." + padded)

    def test_start_never_prints_the_id_token(self):
        home = tempfile.mkdtemp()
        orig = signin.HOME
        signin.HOME = home
        try:
            signin.write_private("creds.json", {"client_id": "cid", "email": "u@example.com", "id_token": "SECRET.ID.TOKEN"})
            import io, contextlib
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                signin.start()
            self.assertNotIn("SECRET", buf.getvalue())
            self.assertIn("login_hint=u%40example.com", buf.getvalue())
            self.assertEqual(os.stat(os.path.join(home, "creds.json")).st_mode & 0o777, 0o600)
        finally:
            signin.HOME = orig
            shutil.rmtree(home, ignore_errors=True)


@unittest.skipUnless(os.environ.get("LIVE") == "1", "live tests need LIVE=1")
class Live(unittest.TestCase):
    MODEL = os.environ.get("TEST_MODEL", "")

    @classmethod
    def setUpClass(cls):
        from openai import OpenAI
        cls.cl = OpenAI(api_key=os.environ["CONNECTOR_KEY"], base_url=os.environ["CONNECTOR_URL"], max_retries=0)

    def test_plain(self):
        r = self.cl.chat.completions.create(model=self.MODEL, messages=[
            {"role": "system", "content": "Reply tersely."}, {"role": "user", "content": "Say exactly: ok"}],
            max_completion_tokens=50, temperature=0)
        self.assertIn("ok", r.choices[0].message.content.lower())
        self.assertGreater(r.usage.prompt_tokens, 0)

    def test_parse_pydantic(self):
        from pydantic import BaseModel

        class Obs(BaseModel):
            facts: list[str]
        r = self.cl.chat.completions.parse(model=self.MODEL, response_format=Obs, messages=[
            {"role": "user", "content": "Extract facts: Priya lives in Bristol and plays netball."}])
        self.assertGreaterEqual(len(r.choices[0].message.parsed.facts), 2)

    def test_stream_usage(self):
        s = self.cl.chat.completions.create(model=self.MODEL, stream=True, stream_options={"include_usage": True},
                                            messages=[{"role": "user", "content": "Count 1 to 5 separated by spaces."}])
        text, usage, finish = "", None, None
        for ch in s:
            if ch.choices and ch.choices[0].delta.content:
                text += ch.choices[0].delta.content
            if ch.choices and ch.choices[0].finish_reason:
                finish = ch.choices[0].finish_reason
            if ch.usage:
                usage = ch.usage
        self.assertIn("5", text)
        self.assertEqual(finish, "stop")
        self.assertIsNotNone(usage)

    def test_tool_round_trip(self):
        tools = [{"type": "function", "function": {"name": "search_notes", "description": "Search saved notes",
                  "parameters": {"type": "object", "properties": {"q": {"type": "string"}}, "required": ["q"]}}}]
        msgs = [{"role": "system", "content": "Use search_notes before answering."},
                {"role": "user", "content": "What sport does Priya play?"}]
        r = self.cl.chat.completions.create(model=self.MODEL, messages=msgs, tools=tools)
        self.assertEqual(r.choices[0].finish_reason, "tool_calls")
        call = r.choices[0].message.tool_calls[0]
        msgs += [{"role": "assistant", "content": None, "tool_calls": [call.model_dump()]},
                 {"role": "tool", "tool_call_id": call.id, "content": "Priya plays netball on Tuesdays."}]
        r2 = self.cl.chat.completions.create(model=self.MODEL, messages=msgs, tools=tools)
        self.assertIn("netball", r2.choices[0].message.content.lower())

    def test_json_object(self):
        r = self.cl.chat.completions.create(model=self.MODEL, response_format={"type": "json_object"},
                                            messages=[{"role": "user", "content": "Return json with key colour = red."}])
        self.assertEqual(json.loads(r.choices[0].message.content).get("colour"), "red")

    def test_bad_key(self):
        from openai import OpenAI, AuthenticationError
        bad = OpenAI(api_key="nope", base_url=os.environ["CONNECTOR_URL"], max_retries=0)
        with self.assertRaises(AuthenticationError):
            bad.chat.completions.create(model=self.MODEL, messages=[{"role": "user", "content": "x"}])


if __name__ == "__main__":
    unittest.main(verbosity=2)
