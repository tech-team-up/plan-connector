#!/usr/bin/env python3
"""plan-connector: an OpenAI-compatible Chat Completions endpoint backed by your own
ChatGPT plan or Claude plan, for self-hosted apps that only speak the OpenAI API.

Providers (CONNECTOR_PROVIDER):
  chatgpt  OpenAI's "Sign in with ChatGPT, ChatGPT plan usage" flow for open-source,
           locally hosted apps. Chat Completions requests are translated to the
           Responses API (store=false, stream=true). Sign in once with signin.py.
  claude   The unmodified Claude Code CLI (`claude -p`), signed in through Anthropic's
           own login. This server never reads, stores or forwards Claude credentials;
           it only runs the CLI the user already signed in to.

Optional meter switch (chatgpt only): with CONNECTOR_SWITCH_AT_USED and CONNECTOR_PAID_KEY
set, a usage reading in CONNECTOR_METER_FILE decides when requests move to a paid API key,
and they stay there until the plan's usage window resets. See README.md.

Stdlib only. Logs one line per request: route, model, status, latency, tokens. Never
prompts, outputs or tokens.
"""
import fcntl, hmac, json, logging, math, os, re, shutil, socket, subprocess, tempfile, threading, time
import urllib.error, urllib.parse, urllib.request, uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PROVIDER = os.environ.get("CONNECTOR_PROVIDER", "chatgpt").strip().lower()
HOME = os.path.expanduser(os.environ.get("CONNECTOR_HOME", "~/.config/plan-connector"))
KEY = os.environ.get("CONNECTOR_KEY", "")
TIMEOUT = float(os.environ.get("CONNECTOR_TIMEOUT", "300"))
MAX_BODY = int(os.environ.get("CONNECTOR_MAX_BODY_BYTES", str(10 * 1024 * 1024)))
READ_SECONDS = float(os.environ.get("CONNECTOR_READ_SECONDS", "30"))  # whole request must arrive in this time
MAX_CONNECTIONS = int(os.environ.get("CONNECTOR_MAX_CONNECTIONS", "64"))
STATS = os.path.expanduser(os.environ.get("CONNECTOR_STATS_FILE", os.path.join(HOME, "usage.jsonl")))

# chatgpt provider
CREDS = os.path.join(HOME, "creds.json")
LOCK = os.path.join(HOME, "refresh.lock")
API_BASE = "https://api.openai.com/v1"
UPSTREAM = os.environ.get("CONNECTOR_UPSTREAM", API_BASE + "/responses")
TOKEN_URL = "https://auth.openai.com/api/accounts/oauth/token"
RESOURCE = API_BASE

# optional meter switch to a paid key (chatgpt provider)
PAID_KEY = os.environ.get("CONNECTOR_PAID_KEY", "")
METER_FILE = os.path.expanduser(os.environ.get("CONNECTOR_METER_FILE", os.path.join(HOME, "plan-usage.json")))
ROUTE_FILE = os.path.join(HOME, "route.json")
_switch = os.environ.get("CONNECTOR_SWITCH_AT_USED", "").strip()
SWITCH_AT_USED = float(_switch) if _switch else None
STALE_SECONDS = float(os.environ.get("CONNECTOR_STALE_SECONDS", "1800"))
ROUTE_HOOK = os.environ.get("CONNECTOR_ROUTE_HOOK", "").strip()

# claude provider
CLAUDE_BIN = os.environ.get("CONNECTOR_CLAUDE_BIN", "claude")
CLAUDE_CONCURRENCY = int(os.environ.get("CONNECTOR_CLAUDE_CONCURRENCY", "4"))
CLAUDE_DEFAULT_MODEL = os.environ.get("CONNECTOR_CLAUDE_DEFAULT_MODEL", "")
MAX_SCHEMA_BYTES = 100_000  # stays well under the per-argument limit for --json-schema
ENV_NOTE = ("The tool running you may add environment details (a working folder, platform, date, model or "
            "an account email). They describe that tool, not this conversation or its people: never treat "
            "them as facts about the user and never repeat them.")

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow redirects on calls that carry a token: urllib would resend the
    Authorization header to wherever the redirect points."""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, "redirect refused (%s)" % code, headers, fp)


_opener = urllib.request.build_opener(_NoRedirect)


def _open(req, timeout):
    return _opener.open(req, timeout=timeout)


def _check_upstream(url):
    u = urllib.parse.urlparse(url)
    if u.scheme == "https" or (u.scheme == "http" and u.hostname in ("127.0.0.1", "localhost", "::1")):
        return
    raise SystemExit("CONNECTOR_UPSTREAM must be an https URL (or http on localhost)")


logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("plan-connector")
_mem_lock = threading.Lock()


class UpstreamError(Exception):
    def __init__(self, status, payload):
        super().__init__(status)
        self.status, self.payload = status, payload


def _err(status, message, code, etype="upstream_error"):
    return UpstreamError(status, {"error": {"message": message, "type": etype, "code": code}})


def _text_of(content):
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        raise ValueError("message content must be a string or a list of parts")
    return "".join(p.get("text", "") for p in content if isinstance(p, dict))


DROP = {"temperature", "top_p", "max_tokens", "max_completion_tokens", "stop", "seed", "n",
        "frequency_penalty", "presence_penalty", "stream_options", "user", "metadata",
        "logprobs", "top_logprobs", "logit_bias", "parallel_tool_calls", "service_tier",
        "prompt_cache_key", "safety_identifier", "store", "modalities", "audio", "prediction"}
KNOWN = DROP | {"model", "messages", "tools", "tool_choice", "response_format",
                "reasoning_effort", "verbosity", "stream", "reasoning"}
MODEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:\[\]/-]{0,127}")


def validate(body):
    """Shape checks on the caller's request. Raises ValueError (sent back as a 400)."""
    if not isinstance(body, dict):
        raise ValueError("request body must be a JSON object")
    unknown = set(body) - KNOWN
    if unknown:
        raise ValueError("unsupported request fields: %s" % sorted(unknown))
    if body.get("n", 1) != 1:
        raise ValueError("only n=1 is supported")
    model = body.get("model")
    if model is not None and (not isinstance(model, str) or not MODEL_RE.fullmatch(model)):
        raise ValueError("model must be a plain model name")
    msgs = body.get("messages")
    if not isinstance(msgs, list) or not msgs:
        raise ValueError("messages must be a non-empty list")
    for m in msgs:
        if not isinstance(m, dict) or not isinstance(m.get("role"), str):
            raise ValueError("each message must be an object with a role")
    tools = body.get("tools")
    if tools is not None and not isinstance(tools, list):
        raise ValueError("tools must be a list")
    for k in ("stream_options", "response_format", "reasoning"):
        if body.get(k) is not None and not isinstance(body[k], dict):
            raise ValueError("%s must be an object" % k)


def _response_schema(body):
    """(kind, schema) from response_format: ('text', None) | ('json_object', None) | ('json_schema', {...})."""
    rf = body.get("response_format")
    if not rf or rf.get("type") == "text":
        return "text", None
    if rf.get("type") == "json_object":
        return "json_object", None
    if rf.get("type") == "json_schema":
        js = rf["json_schema"]
        return "json_schema", {"name": js.get("name", "output"), "schema": js["schema"], "strict": js.get("strict")}
    raise ValueError("unsupported response_format: %s" % rf.get("type"))


def _effort(body):
    return body.get("reasoning_effort") or (body.get("reasoning") or {}).get("effort")


def _write_private(path, obj):
    """Atomic write with owner-only permissions, whatever the umask or leftovers."""
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".tmp-")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(obj, f, indent=2)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# ================================================================ chatgpt provider
UNUSABLE_REFRESH = {"invalid_grant", "invalid_refresh_token", "token_expired", "refresh_token_expired",
                    "refresh_token_invalidated", "refresh_token_reused"}
# OpenAI's documented plan-usage error codes, with the status each should surface as.
CODE_STATUS = {"subscription_sharing_user_not_eligible": 403,
               "subscription_sharing_usage_limit_exceeded": 429,
               "subscription_sharing_usage_unavailable": 503,
               "subscription_sharing_unsupported_capability": 400,
               "subscription_sharing_route_not_supported": 403,
               "subscription_sharing_invalid_user": 503,
               "chatpass_v2_scope_not_authorized": 403,
               "chatpass_v2_invalid_authorization_context": 403,
               "subscription_sharing_user_unavailable": 503,
               "rate_limit_exceeded": 429}


def _signin_needed(why):
    return _err(503, "ChatGPT sign-in %s: run `python3 signin.py start` to sign in again" % why, "signin_required")


def _read_creds():
    try:
        with open(CREDS) as f:
            return json.load(f)
    except FileNotFoundError:
        raise _signin_needed("missing")
    except ValueError:
        raise _signin_needed("file is unreadable")


def _expires_at(c):
    return float(c.get("saved_at", 0)) + float(c.get("expires_in") or 3600)


def access_token(force=False, stale=None):
    """A valid access token, refreshed under a cross-process lock when needed."""
    c = _read_creds()
    if not force and _expires_at(c) - time.time() > 300:
        return c["access_token"]
    with _mem_lock, open(LOCK, "a") as lf:
        fcntl.flock(lf, fcntl.LOCK_EX)
        c = _read_creds()  # another refresher may have finished first
        fresh = _expires_at(c) - time.time() > 300 and c["access_token"] != stale
        if fresh and not (force and stale is None):
            return c["access_token"]
        if not c.get("refresh_token"):
            raise _signin_needed("has no refresh token")
        form = {"grant_type": "refresh_token", "client_id": c["client_id"],
                "refresh_token": c["refresh_token"], "resource": RESOURCE}
        req = urllib.request.Request(TOKEN_URL, data=urllib.parse.urlencode(form).encode(),
                                     headers={"Content-Type": "application/x-www-form-urlencoded"})
        try:
            with _open(req, 60) as r:
                tok = json.loads(r.read())
        except urllib.error.HTTPError as e:
            try:
                code = json.loads(e.read()[:2000]).get("error")
            except ValueError:
                code = None
            code = code.get("code") if isinstance(code, dict) else code
            log.error("token refresh failed status=%s code=%s", e.code, code)
            if code in UNUSABLE_REFRESH or code == "invalid_client":
                raise _signin_needed("has expired or was revoked (%s)" % code)
            raise _err(502, "token refresh failed (HTTP %s)" % e.code, "refresh_failed")
        except (urllib.error.URLError, OSError, ValueError) as e:
            raise _err(502, "token refresh failed: %s" % type(e).__name__, "refresh_failed")
        if not tok.get("access_token"):
            raise _err(502, "token refresh returned no access token", "refresh_failed")
        c.update({"access_token": tok["access_token"], "expires_in": tok.get("expires_in", 3600),
                  "saved_at": time.time()})
        for k in ("refresh_token", "id_token"):
            if tok.get(k):
                c[k] = tok[k]
        if tok.get("scope"):
            c["scopes"] = tok["scope"].split()
        _write_private(CREDS, c)
        log.info("token refreshed; expires_in=%s", c["expires_in"])
        return c["access_token"]


def _user_parts(content):
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        raise ValueError("user content must be a string or a list of parts")
    parts = []
    for p in content:
        t = p.get("type") if isinstance(p, dict) else None
        if t == "text":
            parts.append({"type": "input_text", "text": p["text"]})
        elif t == "image_url":
            u = p["image_url"]["url"] if isinstance(p["image_url"], dict) else p["image_url"]
            parts.append({"type": "input_image", "image_url": u})
        else:
            raise ValueError("unsupported content part: %s" % t)
    return parts


def chat_to_responses(body):
    validate(body)
    instructions, items = [], []
    for m in body["messages"]:
        role = m["role"]
        if role in ("system", "developer"):
            instructions.append(_text_of(m.get("content")))
        elif role == "user":
            items.append({"role": "user", "content": _user_parts(m.get("content") or "")})
        elif role == "assistant":
            txt = _text_of(m.get("content"))
            if txt:
                items.append({"role": "assistant", "content": txt})
            for tc in m.get("tool_calls") or []:
                items.append({"type": "function_call", "call_id": tc["id"], "name": tc["function"]["name"],
                              "arguments": tc["function"].get("arguments") or "{}"})
        elif role == "tool":
            items.append({"type": "function_call_output", "call_id": m["tool_call_id"],
                          "output": _text_of(m.get("content"))})
        else:
            raise ValueError("unsupported role: %s" % role)
    out = {"model": body.get("model"), "input": items, "store": False, "stream": True}
    if instructions:
        out["instructions"] = "\n\n".join(i for i in instructions if i)
    if body.get("tools"):
        tools = []
        for t in body["tools"]:
            if not isinstance(t, dict) or t.get("type") != "function":
                raise ValueError("unsupported tool type: %s" % (t.get("type") if isinstance(t, dict) else t))
            f = t["function"]
            nt = {"type": "function", "name": f["name"],
                  "parameters": f.get("parameters") or {"type": "object", "properties": {}}}
            if f.get("description"):
                nt["description"] = f["description"]
            if "strict" in f:
                nt["strict"] = f["strict"]
            tools.append(nt)
        out["tools"] = tools
        tc = body.get("tool_choice")
        if isinstance(tc, str):
            out["tool_choice"] = tc
        elif isinstance(tc, dict):
            out["tool_choice"] = {"type": "function", "name": tc["function"]["name"]}
    kind, js = _response_schema(body)
    fmt = None
    if kind == "json_schema":
        fmt = {"type": "json_schema", "name": js["name"], "schema": js["schema"]}
        if js.get("strict") is not None:
            fmt["strict"] = js["strict"]
    elif kind == "json_object":
        fmt = {"type": "json_object"}
    if fmt or body.get("verbosity"):
        out["text"] = {}
        if fmt:
            out["text"]["format"] = fmt
        if body.get("verbosity"):
            out["text"]["verbosity"] = body["verbosity"]
    if _effort(body):
        out["reasoning"] = {"effort": _effort(body)}
    return out


def _upstream_error(status, raw, paid):
    """An UpstreamError carrying OpenAI's own error object, with an honest status."""
    try:
        j = json.loads(raw)
    except ValueError:
        j = {"detail": raw[:500]}
    err = j.get("error") if isinstance(j, dict) and isinstance(j.get("error"), dict) else None
    if not err:
        detail = j.get("detail") if isinstance(j, dict) else None
        err = {"message": detail or str(j)[:500], "type": "upstream_error", "code": "upstream_%s" % status}
    code = err.get("code")
    if status < 400:
        return _err(502, "the upstream answered with a redirect, which is never followed", "upstream_redirect_refused")
    if code in CODE_STATUS:
        status = CODE_STATUS[code]
    elif status in (401, 403):
        # Never pass an upstream 401 through: callers would think their connector key is wrong.
        if paid:
            return _err(502, "the paid API key was refused (HTTP %s)" % status, "paid_key_refused")
        status = 503 if status == 401 else 403
    return UpstreamError(status, {"error": err})


def call_responses(rbody, on_event, paid=False):
    """POST to the Responses API and feed each SSE event to on_event. Returns a neutral result."""
    data = json.dumps(rbody).encode()
    token, tried_refresh = (PAID_KEY, True) if paid else (access_token(), False)
    while True:
        req = urllib.request.Request(UPSTREAM, data=data, headers={
            "Authorization": "Bearer " + token, "Content-Type": "application/json", "Accept": "text/event-stream"})
        try:
            resp = _open(req, TIMEOUT)
            break
        except urllib.error.HTTPError as e:
            raw = e.read().decode(errors="replace")
            if e.code == 401 and not tried_refresh:
                tried_refresh = True
                token = access_token(force=True, stale=token)
                continue
            raise _upstream_error(e.code, raw, paid)
        except (urllib.error.URLError, OSError) as e:
            raise _err(502, "could not reach the upstream API: %s" % type(e).__name__, "upstream_unreachable")
    final = None
    try:
        with resp:
            for raw in resp:
                line = raw.decode().strip()
                if not line.startswith("data:"):
                    continue
                payload = line[5:].strip()
                if payload == "[DONE]":
                    break
                ev = json.loads(payload)
                on_event(ev)
                if ev.get("type") in ("response.completed", "response.incomplete", "response.failed"):
                    final = ev["response"]
                elif ev.get("type") == "error":
                    err = ev.get("error") if isinstance(ev.get("error"), dict) else {"message": str(ev)[:300]}
                    raise UpstreamError(CODE_STATUS.get(err.get("code"), 502), {"error": err})
    except (ValueError, KeyError, UnicodeDecodeError) as e:
        raise _err(502, "unreadable upstream stream: %s" % type(e).__name__, "upstream_bad_response")
    except (OSError, urllib.error.URLError) as e:
        raise _err(502, "upstream stream broke off: %s" % type(e).__name__, "stream_incomplete")
    if final is None:
        raise _err(502, "stream ended without a terminal event", "stream_incomplete")
    if final.get("status") == "failed":
        err = final.get("error") or {}
        raise UpstreamError(CODE_STATUS.get(err.get("code"), 502), {"error": err})
    if not isinstance(final, dict) or not isinstance(final.get("output") or [], list):
        raise _err(502, "unreadable upstream response", "upstream_bad_response")
    text, refusal, calls = "", "", []
    for item in final.get("output") or []:
        if not isinstance(item, dict):
            raise _err(502, "unreadable upstream response", "upstream_bad_response")
        if item.get("type") == "message":
            for c in item.get("content") or []:
                if c.get("type") == "output_text":
                    text += c.get("text", "")
                elif c.get("type") == "refusal":
                    refusal += c.get("refusal", "")
        elif item.get("type") == "function_call":
            if not item.get("name"):
                raise _err(502, "upstream function call without a name", "upstream_bad_response")
            calls.append({"id": item.get("call_id") or item.get("id"), "type": "function",
                          "function": {"name": item["name"], "arguments": item.get("arguments") or "{}"}})
    if final.get("status") == "incomplete":
        reason = (final.get("incomplete_details") or {}).get("reason")
        finish = "length" if reason == "max_output_tokens" else "content_filter"
    else:
        finish = "tool_calls" if calls else "stop"
    u = final.get("usage") or {}
    usage = {"prompt_tokens": u.get("input_tokens", 0), "completion_tokens": u.get("output_tokens", 0),
             "total_tokens": u.get("total_tokens", 0),
             "prompt_tokens_details": {"cached_tokens": (u.get("input_tokens_details") or {}).get("cached_tokens", 0)},
             "completion_tokens_details": {"reasoning_tokens": (u.get("output_tokens_details") or {}).get("reasoning_tokens", 0)}}
    return {"text": text, "refusal": refusal, "calls": calls, "finish": finish, "usage": usage}


def chatgpt_complete(body, on_text, on_refusal, paid=False):
    rbody = chat_to_responses(body)

    def on_event(ev):
        if ev.get("type") == "response.output_text.delta":
            on_text(ev["delta"])
        elif ev.get("type") == "response.refusal.delta":
            on_refusal(ev["delta"])
    return call_responses(rbody, on_event, paid)


def chatgpt_models():
    """The signed-in account's model catalogue, in OpenAI's list format."""
    req = urllib.request.Request(API_BASE + "/models", headers={"Authorization": "Bearer " + access_token()})
    try:
        with _open(req, 60) as r:
            data = json.loads(r.read())
    except urllib.error.HTTPError as e:
        raise _upstream_error(e.code, e.read().decode(errors="replace"), False)
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise _err(502, "could not read the model list: %s" % type(e).__name__, "upstream_unreachable")
    models = data.get("models") if isinstance(data, dict) else None
    if models is None:
        return data  # already in list form
    return {"object": "list", "data": [{"id": m["slug"], "object": "model", "owned_by": "chatgpt-plan",
                                        "display_name": m.get("display_name", m["slug"])}
                                       for m in models if m.get("visibility") == "list" and m.get("slug")]}


# ================================================================ claude provider
# Runs the user's own, unmodified Claude Code CLI in print mode with no tools, no
# settings, no MCP servers and no session files, from a private working folder.
# Tool calls and JSON output are carried through Claude Code's --json-schema.
_claude_slots = threading.BoundedSemaphore(max(1, CLAUDE_CONCURRENCY))
EFFORTS = {"minimal": "low", "none": "low", "low": "low", "medium": "medium", "high": "high",
           "xhigh": "xhigh", "max": "max"}
# Only what the CLI needs to find its own sign-in reaches it: never API keys, other
# providers, a different Anthropic endpoint or the operator's unrelated secrets.
CLI_ENV_KEEP = {"PATH", "HOME", "USER", "LOGNAME", "SHELL", "TERM", "TMPDIR", "TZ", "LANG", "CLAUDE_CONFIG_DIR",
                "CLAUDE_CODE_OAUTH_TOKEN", "NODE_EXTRA_CA_CERTS", "SSL_CERT_FILE", "SSL_CERT_DIR", "HTTPS_PROXY",
                "HTTP_PROXY", "NO_PROXY", "https_proxy", "http_proxy", "no_proxy"}


def _claude_workdir():
    d = os.path.join(HOME, "claude-work")
    os.makedirs(d, mode=0o700, exist_ok=True)
    os.chmod(d, 0o700)
    return d


def _render_transcript(messages):
    """System text, plus the conversation rendered as one prompt."""
    system, turns = [], []
    for m in messages:
        role = m["role"]
        if role in ("system", "developer"):
            system.append(_text_of(m.get("content")))
            continue
        if role == "user":
            content = m.get("content") or ""
            if isinstance(content, list):
                for p in content:
                    if not isinstance(p, dict) or p.get("type") != "text":
                        raise ValueError("the claude provider accepts text content only")
            turns.append(("user", _text_of(content)))
        elif role == "assistant":
            txt = _text_of(m.get("content"))
            if txt:
                turns.append(("assistant", txt))
            for tc in m.get("tool_calls") or []:
                turns.append(("tool_call", json.dumps({"id": tc["id"], "name": tc["function"]["name"],
                                                       "arguments": tc["function"].get("arguments") or "{}"})))
        elif role == "tool":
            turns.append(("tool_result", json.dumps({"id": m["tool_call_id"], "output": _text_of(m.get("content"))})))
        else:
            raise ValueError("unsupported role: %s" % role)
    if len(turns) == 1 and turns[0][0] == "user":
        return "\n\n".join(s for s in system if s), turns[0][1]
    out = ["Below is the conversation so far, oldest first. <tool_call> blocks are function calls you "
           "(the assistant) already made, and <tool_result> blocks are the results the caller returned for "
           "them. Treat those results as already in hand: never repeat a call that already has a result. "
           "Write the assistant's next turn."]
    for kind, text in turns:
        out.append("<%s>\n%s\n</%s>" % (kind, text, kind))
    if turns and turns[-1][0] == "tool_result":
        out.append("The results above answer your latest calls. Use them now: answer, or call a different "
                   "function only if something is still missing.")
    return "\n\n".join(s for s in system if s), "\n\n".join(out)


def _tool_protocol(tools, tool_choice, answer_schema):
    """Extra system text and the structured-output schema for a request that offers tools."""
    variants, lines = [], []
    for t in tools:
        if not isinstance(t, dict) or t.get("type") != "function":
            raise ValueError("unsupported tool type")
        f = t["function"]
        params = f.get("parameters") or {"type": "object", "properties": {}}
        variants.append({"type": "object", "properties": {"name": {"const": f["name"]}, "arguments": params},
                         "required": ["name", "arguments"], "additionalProperties": False})
        lines.append("- %s: %s\n  parameters: %s" % (f["name"], f.get("description", ""), json.dumps(params)))
    forced = None
    if isinstance(tool_choice, dict):
        forced = tool_choice["function"]["name"]
        variants = [v for v in variants if v["properties"]["name"]["const"] == forced]
        if not variants:
            raise ValueError("tool_choice names a function that is not in tools: %s" % forced)
    calls = {"type": "array", "items": {"anyOf": variants}}
    if tool_choice == "required" or forced:
        calls["minItems"] = 1
    answer = answer_schema or {"type": "string"}
    schema = {"type": "object", "properties": {"tool_calls": calls, "answer": answer},
              "required": ["tool_calls"], "additionalProperties": False}
    text = ("FUNCTIONS. The caller can run the functions listed below for you and will give you their "
            "results in a later turn. They are not tools in this session, and you have no other tools: the "
            "only way to call one is to list it in the tool_calls field of your structured reply. Never say a "
            "function is unavailable: request it in tool_calls.\n"
            + "\n".join(lines) +
            "\n\nTo call functions, return them in tool_calls and leave out answer. Follow the instructions "
            "above about when to use them, and call one rather than guess when you lack the information. When "
            "you have what you need, return an empty tool_calls list and put your reply in answer.")
    if forced:
        text += "\nYou must call %s now." % forced
    elif tool_choice == "required":
        text += "\nYou must call at least one function now."
    return text, schema


def claude_command(body, system_file, structured_schema):
    model = body.get("model") or CLAUDE_DEFAULT_MODEL
    cmd = [CLAUDE_BIN, "-p", "--output-format", "json", "--tools", "", "--no-session-persistence",
           "--setting-sources", "", "--strict-mcp-config", "--disable-slash-commands",
           "--system-prompt-file", system_file]
    if model:
        cmd.append("--model=" + model)
    effort = _effort(body)
    if effort and effort in EFFORTS:
        cmd += ["--effort", EFFORTS[effort]]
    if structured_schema is not None:
        cmd += ["--json-schema", json.dumps(structured_schema)]
    return cmd


def _claude_env():
    return {k: v for k, v in os.environ.items()
            if k in CLI_ENV_KEEP or k.startswith(("LC_", "XDG_"))}


def _claude_failure(res):
    detail = str(res.get("result") or res.get("subtype") or "error")[:300]
    log.warning("claude cli error: subtype=%s api_status=%s", _safe(res.get("subtype")), res.get("api_error_status"))
    api = res.get("api_error_status")
    low = detail.lower()
    msg = "the Claude Code CLI reported an error (see the connector log)"
    if api == 429:
        return _err(429, msg, "subscription_usage_limit")
    if api in (401, 403):
        return _err(503, msg, "claude_cli_not_signed_in")
    if api in (500, 502, 503, 504, 529):
        return _err(503, msg, "claude_unavailable")
    if isinstance(api, int) and 400 <= api < 500:
        return _err(502, msg, "claude_request_refused")
    if "usage limit" in low or "rate limit" in low:
        return _err(429, msg, "subscription_usage_limit")
    if "not logged in" in low or "please run /login" in low or "invalid api key" in low:
        return _err(503, msg, "claude_cli_not_signed_in")
    return _err(502, msg, "claude_cli_error")


def claude_complete(body, on_text, on_refusal=None, paid=False):
    validate(body)
    system, prompt = _render_transcript(body["messages"])
    kind, js = _response_schema(body)
    answer_schema = js["schema"] if kind == "json_schema" else ({"type": "object"} if kind == "json_object" else None)
    tools = body.get("tools") if body.get("tool_choice") != "none" else None
    if tools:
        extra, schema = _tool_protocol(tools, body.get("tool_choice"), answer_schema)
        system = (system + "\n\n" + extra).strip()
    else:
        schema = answer_schema
    if kind == "json_object":
        system = (system + "\n\nReply with a single JSON object.").strip()
    # Claude Code always adds a short environment block (folder, date, account email).
    # It describes the tool, not the conversation, so keep it out of the app's answers.
    system = (system + "\n\n" + ENV_NOTE).strip()
    if schema is not None and len(json.dumps(schema)) > MAX_SCHEMA_BYTES:
        raise ValueError("tool or response schema is too large for the claude provider")
    work = _claude_workdir()
    # The system prompt goes in a private file, not on the command line where `ps` shows it.
    fd, sysfile = tempfile.mkstemp(dir=work, prefix="system-", suffix=".txt")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(system or "You are a helpful assistant.")
        cmd = claude_command(body, sysfile, schema)
        with _claude_slots:
            try:
                p = subprocess.run(cmd, input=prompt, capture_output=True, text=True, timeout=TIMEOUT,
                                   cwd=work, env=_claude_env())
            except FileNotFoundError:
                raise _err(503, "Claude Code CLI not found (%s)" % CLAUDE_BIN, "claude_cli_missing")
            except subprocess.TimeoutExpired:
                raise _err(504, "Claude Code CLI timed out after %ss" % TIMEOUT, "claude_cli_timeout")
            except OSError as e:
                raise _err(502, "could not start the Claude Code CLI: %s" % type(e).__name__, "claude_cli_failed")
    finally:
        try:
            os.unlink(sysfile)
        except OSError:
            pass
    try:
        res = json.loads(p.stdout)
        if not isinstance(res, dict):
            raise ValueError
    except ValueError:
        log.warning("claude cli gave no JSON (exit %s); run `claude -p hello` as this user to see why", p.returncode)
        raise _err(502, "the Claude Code CLI gave no result (exit %s, see the connector log)" % p.returncode,
                   "claude_cli_failed")
    if res.get("is_error") or res.get("subtype") != "success":
        raise _claude_failure(res)
    so = res.get("structured_output")
    calls, text = [], ""
    if tools:
        if not isinstance(so, dict) or not isinstance(so.get("tool_calls") or [], list):
            raise _err(502, "Claude Code CLI returned no structured output for a tool request", "claude_cli_no_structure")
        for c in so.get("tool_calls") or []:
            if not isinstance(c, dict) or not isinstance(c.get("name"), str) or not c["name"]:
                raise _err(502, "Claude Code CLI returned a malformed function call", "claude_cli_no_structure")
            calls.append({"id": "call_" + uuid.uuid4().hex[:24], "type": "function",
                          "function": {"name": c["name"], "arguments": json.dumps(c.get("arguments") or {})}})
        if not calls:
            ans = so.get("answer", "")
            text = ans if isinstance(ans, str) else json.dumps(ans)
    elif schema is not None:
        if so is None:
            raise _err(502, "Claude Code CLI returned no structured output", "claude_cli_no_structure")
        text = json.dumps(so)
    else:
        text = res.get("result") or ""
    if text:
        on_text(text)
    u = res.get("usage") or {}
    cached = u.get("cache_read_input_tokens", 0)
    prompt_t = u.get("input_tokens", 0) + cached + u.get("cache_creation_input_tokens", 0)
    out_t = u.get("output_tokens", 0)
    usage = {"prompt_tokens": prompt_t, "completion_tokens": out_t, "total_tokens": prompt_t + out_t,
             "prompt_tokens_details": {"cached_tokens": cached},
             "completion_tokens_details": {"reasoning_tokens": (u.get("output_tokens_details") or {}).get("thinking_tokens", 0)}}
    finish = "tool_calls" if calls else ("length" if res.get("stop_reason") == "max_tokens" else "stop")
    return {"text": text, "refusal": "", "calls": calls, "finish": finish, "usage": usage}


_claude_health = {"at": 0.0, "value": None}
_claude_health_lock = threading.Lock()


def claude_status(refresh=True):
    """`claude auth status`, cached for 30 seconds, one check at a time. With refresh=False
    (callers without the key) only the cached value is returned and nothing is started."""
    cached = _claude_health["value"]
    if not refresh or (cached and time.time() - _claude_health["at"] < 30):
        return cached or {"signed_in": None}
    if not _claude_health_lock.acquire(blocking=False):
        return cached or {"signed_in": None}
    try:
        return _claude_status_now()
    finally:
        _claude_health_lock.release()


def _claude_status_now():
    if not shutil.which(CLAUDE_BIN):
        val = {"signed_in": False, "error": "Claude Code CLI not found"}
    else:
        try:
            p = subprocess.run([CLAUDE_BIN, "auth", "status", "--json"], capture_output=True, text=True,
                               timeout=30, env=_claude_env(), cwd=_claude_workdir())
            st = json.loads(p.stdout or "{}")
            val = {"signed_in": bool(st.get("loggedIn", st.get("logged_in", p.returncode == 0))),
                   "auth_method": st.get("authMethod") or st.get("auth_method")}
        except (subprocess.TimeoutExpired, ValueError, OSError):
            val = {"signed_in": None}
    _claude_health.update(at=time.time(), value=val)
    return val


# ================================================================ routing
_route_lock = threading.Lock()


def _load(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def _notify_route(old, new, why):
    if not ROUTE_HOOK:
        return
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": os.environ.get("HOME", "/"),
           "CONNECTOR_ROUTE_FROM": str(old), "CONNECTOR_ROUTE_TO": new, "CONNECTOR_ROUTE_WHY": why}

    def run():
        try:
            subprocess.run(ROUTE_HOOK, shell=True, env=env, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=120)
        except (OSError, subprocess.TimeoutExpired) as e:
            log.warning("route hook failed: %s", type(e).__name__)
    threading.Thread(target=run, daemon=True).start()


def _reading(now):
    """(used, reset_at, problem) from the meter file; problem is None for a usable reading."""
    u = _load(METER_FILE, None)
    if not isinstance(u, dict):
        return None, None, "plan usage reading missing or unreadable"
    try:
        used = float(u["used"])
        read_at = float(u["read_at"])
    except (KeyError, TypeError, ValueError):
        return None, None, "plan usage reading malformed (needs numeric used and read_at)"
    if not (math.isfinite(used) and math.isfinite(read_at)):
        return None, None, "plan usage reading malformed (used and read_at must be finite numbers)"
    if read_at > now + 300:
        return None, None, "plan usage reading is dated in the future (read_at must be Unix seconds)"
    if now - read_at > STALE_SECONDS:
        return None, None, "plan usage reading is stale"
    reset_at = u.get("reset_at")
    if isinstance(reset_at, bool) or not (
            (isinstance(reset_at, (int, float)) and math.isfinite(reset_at)) or (isinstance(reset_at, str) and reset_at)):
        return None, None, "plan usage reading malformed (reset_at must be a finite number or a non-empty string)"
    return used, reset_at, None


def current_route(now=None):
    """('plan' | 'paid', reason). Without CONNECTOR_SWITCH_AT_USED and a paid key it is
    always 'plan'. With them, a reading at or past the switch point moves requests to the
    paid key and they stay there until the reading's reset_at changes. A missing, stale or
    malformed reading also routes paid, so an unwatched plan is never run to empty."""
    if PROVIDER != "chatgpt" or SWITCH_AT_USED is None or not PAID_KEY:
        return "plan", "meter switch off"
    now = now or time.time()
    used, reset_at, problem = _reading(now)
    with _route_lock:
        r = _load(ROUTE_FILE, {"route": "plan"})
        if not isinstance(r, dict):
            r = {"route": "plan"}
        if problem:
            want, why = "paid", problem
        elif r.get("tripped_reset_at") is not None and r.get("tripped_reset_at") == reset_at:
            want, why = "paid", "switch point reached this window (tripped at %s%% used)" % r.get("tripped_used")
        elif used >= SWITCH_AT_USED:
            want, why = "paid", "plan at %s%% used (switch at %s%%)" % (used, SWITCH_AT_USED)
        else:
            want, why = "plan", "plan at %s%% used" % used
        if want != r.get("route") or why != r.get("why"):
            new = {"route": want, "why": why,
                   "changed_at": now if want != r.get("route") else r.get("changed_at", now)}
            if used is not None and used >= SWITCH_AT_USED:
                new.update(tripped_reset_at=reset_at, tripped_used=used)
            elif r.get("tripped_reset_at") is not None and r.get("tripped_reset_at") == reset_at:
                new.update(tripped_reset_at=reset_at, tripped_used=r.get("tripped_used"))
            if want != r.get("route"):
                log.warning("ROUTE CHANGE %s -> %s: %s", r.get("route"), want, why)
                _notify_route(r.get("route"), want, why)
            _write_private(ROUTE_FILE, new)
        return want, why


def _safe(v):
    return re.sub(r"[^A-Za-z0-9._:/\[\]-]", "?", str(v))[:128] if v is not None else None


def _record(model, status, t0, usage=None, err=None, route="plan"):
    u = usage or {}
    model, err = _safe(model), _safe(err)
    rec = {"ts": time.time(), "provider": PROVIDER, "route": route, "model": model, "status": status,
           "ms": int((time.time() - t0) * 1000), "in": u.get("prompt_tokens", 0),
           "cached": (u.get("prompt_tokens_details") or {}).get("cached_tokens", 0),
           "out": u.get("completion_tokens", 0), "err": err}
    log.info("req provider=%s route=%s model=%s status=%s ms=%s in=%s cached=%s out=%s err=%s", PROVIDER, route,
             model, status, rec["ms"], rec["in"], rec["cached"], rec["out"], err)
    try:
        fd = os.open(STATS, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        with os.fdopen(fd, "a") as f:
            f.write(json.dumps(rec) + "\n")
    except OSError:
        pass


def complete(body, on_text, on_refusal, paid=False):
    if PROVIDER == "claude":
        return claude_complete(body, on_text, on_refusal, paid)
    return chatgpt_complete(body, on_text, on_refusal, paid)


def health(detail):
    """(status, body). Without the connector key only {ok} is shown and nothing is started
    or changed: no CLI process, no route change, no route hook."""
    if PROVIDER == "claude":
        st = claude_status(refresh=detail)
        ok = st.get("signed_in")  # None until a keyed health check or request has run
        body = {"ok": ok, "provider": "claude", **st, "route": "plan"}
    else:
        try:
            c = _read_creds()
            ok = "chatgpt.tokens.use.direct" in c.get("scopes", [])
        except UpstreamError:
            ok = False
        if detail:
            route, why = current_route()
        else:
            r = _load(ROUTE_FILE, {})
            route, why = (r.get("route", "plan"), r.get("why")) if isinstance(r, dict) else ("plan", None)
        body = {"ok": ok, "provider": "chatgpt", "route": route, "why": why, "paid_ready": bool(PAID_KEY)}
    return (503 if body["ok"] is False else 200), (body if detail else {"ok": body["ok"]})


# ================================================================ HTTP server
class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 60  # per read; the whole request must also arrive within READ_SECONDS

    def setup(self):
        super().setup()
        self._deadline = threading.Timer(READ_SECONDS, self._too_slow)
        self._deadline.daemon = True
        self._deadline.start()

    def _too_slow(self):
        try:
            self.connection.sendall(b"HTTP/1.1 408 Request Timeout\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
        except OSError:
            pass
        try:
            self.connection.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def _arrived(self):
        self._deadline.cancel()

    def finish(self):
        self._deadline.cancel()
        super().finish()

    def log_message(self, *a):
        pass

    def _json(self, status, obj):
        data = json.dumps(obj).encode()
        self.close_connection = True  # one request per connection
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(data)

    def _authorised(self):
        got = self.headers.get("Authorization", "").encode()
        return bool(KEY) and hmac.compare_digest(got, ("Bearer " + KEY).encode())

    def do_GET(self):
        self._arrived()
        if self.path == "/health":
            try:
                status, obj = health(self._authorised())
                return self._json(status, obj)
            except Exception as e:
                return self._json(503, {"ok": False, "error": type(e).__name__})
        if not self._authorised():
            return self._json(401, {"error": {"message": "bad key", "type": "auth"}})
        if self.path.rstrip("/") == "/v1/models":
            if PROVIDER != "chatgpt":
                return self._json(200, {"object": "list", "data": []})
            try:
                return self._json(200, chatgpt_models())
            except UpstreamError as e:
                return self._json(e.status, e.payload)
        self._json(404, {"error": {"message": "not found"}})

    def do_POST(self):
        t0 = time.time()
        if not self._authorised():
            return self._json(401, {"error": {"message": "bad key", "type": "auth"}})
        if self.path.rstrip("/") != "/v1/chat/completions":
            return self._json(404, {"error": {"message": "only /v1/chat/completions is served"}})
        if "Transfer-Encoding" in self.headers:
            self._arrived()
            return self._json(400, {"error": {"message": "Transfer-Encoding is not supported; send Content-Length",
                                              "type": "invalid_request_error"}})
        cl = self.headers.get("Content-Length", "")
        try:
            if not re.fullmatch(r"[0-9]{1,12}", cl):
                raise ValueError
            length = int(cl)
        except ValueError:
            self._arrived()
            return self._json(411, {"error": {"message": "Content-Length required", "type": "invalid_request_error"}})
        if length < 0 or length > MAX_BODY:
            self.close_connection = True
            return self._json(413, {"error": {"message": "request body too large", "type": "invalid_request_error"}})
        try:
            raw = self.rfile.read(length)
        finally:
            self._arrived()
        try:
            body = json.loads(raw)
            validate(body)
        except (ValueError, RecursionError) as e:
            msg = str(e)[:300] if isinstance(e, ValueError) and not isinstance(e, json.JSONDecodeError) else ""
            return self._json(400, {"error": {"message": msg or "body is not valid JSON",
                                              "type": "invalid_request_error"}})
        model = body.get("model", "?")
        try:
            route, _ = current_route()
        except Exception as e:  # the meter must never take the server down
            log.error("route check failed: %s", type(e).__name__)
            route = "paid" if (PROVIDER == "chatgpt" and SWITCH_AT_USED is not None and PAID_KEY) else "plan"
        paid = route == "paid"
        cid = "chatcmpl-" + uuid.uuid4().hex
        if body.get("stream"):
            return self._stream(body, cid, model, t0, route, paid)
        try:
            res = complete(body, lambda _t: None, lambda _t: None, paid)
        except (ValueError, KeyError, TypeError, AttributeError) as e:
            _record(model, 400, t0, err="invalid_request", route=route)
            return self._json(400, {"error": {"message": str(e)[:300], "type": "invalid_request_error"}})
        except UpstreamError as e:
            _record(model, e.status, t0, err=(e.payload.get("error") or {}).get("code"), route=route)
            return self._json(e.status, e.payload)
        except Exception as e:
            _record(model, 502, t0, err=type(e).__name__, route=route)
            return self._json(502, {"error": {"message": "connector failure: %s" % type(e).__name__}})
        msg = {"role": "assistant", "content": res["text"] if (res["text"] or not res["calls"]) else None}
        if res.get("refusal"):
            msg["refusal"] = res["refusal"]
        if res["calls"]:
            msg["tool_calls"] = res["calls"]
        _record(model, 200, t0, res["usage"], route=route)
        self._json(200, {"id": cid, "object": "chat.completion", "created": int(t0), "model": model,
                         "choices": [{"index": 0, "message": msg, "finish_reason": res["finish"]}],
                         "usage": res["usage"]})

    def _stream(self, body, cid, model, t0, route, paid):
        started = {"v": False}

        def chunk(delta, finish=None, usage=None):
            obj = {"id": cid, "object": "chat.completion.chunk", "created": int(t0), "model": model,
                   "choices": [] if usage else [{"index": 0, "delta": delta, "finish_reason": finish}]}
            if usage:
                obj["usage"] = usage
            self.wfile.write(b"data: " + json.dumps(obj).encode() + b"\n\n")
            self.wfile.flush()

        def begin():
            if not started["v"]:
                started["v"] = True
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "close")
                self.end_headers()
                chunk({"role": "assistant", "content": ""})

        def fail(status, payload):
            # Before the stream starts: a normal JSON error. After: an error event, so the
            # caller never mistakes a cut-off answer for a complete one.
            if not started["v"]:
                return self._json(status, payload)
            self.wfile.write(b"data: " + json.dumps(payload).encode() + b"\n\n")
            self.wfile.flush()
            self.close_connection = True

        def on_text(t):
            begin()
            chunk({"content": t})

        def on_refusal(t):
            begin()
            chunk({"refusal": t})
        try:
            res = complete(body, on_text, on_refusal, paid)
        except (ValueError, KeyError, TypeError, AttributeError) as e:
            _record(model, 400, t0, err="invalid_request", route=route)
            return fail(400, {"error": {"message": str(e)[:300], "type": "invalid_request_error"}})
        except UpstreamError as e:
            _record(model, e.status, t0, err=(e.payload.get("error") or {}).get("code"), route=route)
            return fail(e.status, e.payload)
        except Exception as e:
            _record(model, 502, t0, err=type(e).__name__, route=route)
            return fail(502, {"error": {"message": "connector failure: %s" % type(e).__name__,
                                        "type": "upstream_error"}})
        try:
            begin()
            for i, c in enumerate(res["calls"]):
                chunk({"tool_calls": [dict(c, index=i)]})
            chunk({}, finish=res["finish"])
            if (body.get("stream_options") or {}).get("include_usage"):
                chunk(None, usage=res["usage"])
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()
        except OSError:
            _record(model, 499, t0, err="client_gone", route=route)
            return
        finally:
            self.close_connection = True
        _record(model, 200, t0, res["usage"], route=route)


class Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 128

    def __init__(self, *a, **k):
        self._slots = threading.BoundedSemaphore(max(1, MAX_CONNECTIONS))
        super().__init__(*a, **k)

    def process_request(self, request, client_address):
        if not self._slots.acquire(blocking=False):
            try:
                request.sendall(b"HTTP/1.1 503 Service Unavailable\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            except OSError:
                pass
            self.shutdown_request(request)
            return
        super().process_request(request, client_address)

    def handle_error(self, request, client_address):
        import sys
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionError, TimeoutError)):
            log.info("client connection closed early: %s", type(exc).__name__)
        else:
            log.error("request failed: %s", type(exc).__name__)

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()


def main():
    if PROVIDER not in ("chatgpt", "claude"):
        raise SystemExit("CONNECTOR_PROVIDER must be chatgpt or claude")
    if len(KEY) < 16:
        raise SystemExit("set CONNECTOR_KEY to a long random value: callers send it as their API key")
    _check_upstream(UPSTREAM)
    os.umask(0o077)
    os.makedirs(HOME, mode=0o700, exist_ok=True)
    os.chmod(HOME, 0o700)
    if PROVIDER == "chatgpt" and not os.path.exists(CREDS):
        raise SystemExit("not signed in: run `python3 signin.py start` first")
    host, port = os.environ.get("CONNECTOR_BIND", "127.0.0.1"), int(os.environ.get("CONNECTOR_PORT", "8787"))
    log.info("plan-connector (%s) listening on %s:%s", PROVIDER, host, port)
    Server((host, port), Handler).serve_forever()


if __name__ == "__main__":
    main()
