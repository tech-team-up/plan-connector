#!/usr/bin/env python3
"""Sign in with ChatGPT (ChatGPT plan usage, open-source flow) for plan-connector.

  python3 signin.py start     print the sign-in URL and save the pending attempt (valid 10 minutes)
  python3 signin.py finish    then paste the full 127.0.0.1:1455 address from the browser when asked
                              (it is read from the prompt, never the command line, so it stays out of history);
                              exchanges the code, checks the ID token (signature, issuer, audience,
                              nonce, expiry) and the plan-usage scope, then writes creds.json (0600)
  python3 signin.py status    show the signed-in account (no secrets)
  python3 signin.py signout   revoke the session at OpenAI and clear the tokens on this machine

After you approve, the browser goes to a 127.0.0.1:1455 address that does not load. That
is expected: copy the whole address from the address bar. The browser can be on any machine.
Never prints tokens. Docs: https://developers.openai.com/siwc/token-sharing-open-source/sign-in
"""
import base64, fcntl, hashlib, json, os, secrets, sys, tempfile, time, urllib.error, urllib.parse, urllib.request, uuid

HOME = os.path.expanduser(os.environ.get("CONNECTOR_HOME", "~/.config/plan-connector"))
AUTH = "https://auth.openai.com/api/accounts/authorize"
TOKEN_URL = "https://auth.openai.com/api/accounts/oauth/token"
JWKS = "https://auth.openai.com/.well-known/jwks.json"
OIDC = "https://auth.openai.com/.well-known/openid-configuration"
ISSUER = "https://auth.openai.com"
RESOURCE = "https://api.openai.com/v1"
REDIRECT = "http://127.0.0.1:1455/auth/callback"
SCOPES = "openid profile email offline_access resource.invoke chatgpt.tokens.use.direct"
APP_NAME = "plan-connector"  # OpenAI asks for the same name on every install


def p(name):
    return os.path.join(HOME, name)


def write_private(name, data):
    os.makedirs(HOME, mode=0o700, exist_ok=True)
    os.chmod(HOME, 0o700)
    fd, tmp = tempfile.mkstemp(dir=HOME, prefix=".tmp-")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, indent=2)
        os.replace(tmp, p(name))
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


class creds_lock:
    """The connector's refresh lock. Hold it across any read-modify-write of creds.json so a
    running connector and this script never overwrite each other's tokens."""
    def __enter__(self):
        os.makedirs(HOME, mode=0o700, exist_ok=True)
        self.f = open(p("refresh.lock"), "a")
        fcntl.flock(self.f, fcntl.LOCK_EX)
        return self

    def __exit__(self, *a):
        self.f.close()


def read(name):
    with open(p(name)) as f:
        return json.load(f)


def b64url(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def unb64(s):
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


# SHA-256 DigestInfo prefix for RSASSA-PKCS1-v1_5 (RFC 8017, section 9.2)
_SHA256_PREFIX = bytes.fromhex("3031300d060960864801650304020105000420")


def verify_rs256(token):
    """Verify an RS256 JWT against the issuer's published keys. Returns its claims."""
    head_b64, body_b64, sig_b64 = token.split(".")
    head = json.loads(unb64(head_b64))
    if head.get("alg") != "RS256":
        raise ValueError("unexpected ID token algorithm %s" % head.get("alg"))
    with urllib.request.urlopen(JWKS, timeout=30) as r:
        keys = json.loads(r.read())["keys"]
    key = next((k for k in keys if k.get("kid") == head.get("kid") and k.get("kty") == "RSA"), None)
    if not key:
        raise ValueError("ID token key id not in the published key set")
    n = int.from_bytes(unb64(key["n"]), "big")
    e = int.from_bytes(unb64(key["e"]), "big")
    if key.get("use") not in (None, "sig") or key.get("alg") not in (None, "RS256"):
        raise ValueError("published key is not an RS256 signing key")
    k = (n.bit_length() + 7) // 8
    raw = unb64(sig_b64)
    sig = int.from_bytes(raw, "big")
    if len(raw) != k or sig >= n:
        raise ValueError("ID token signature has the wrong length")
    em = pow(sig, e, n).to_bytes(k, "big")
    digest = hashlib.sha256((head_b64 + "." + body_b64).encode()).digest()
    want = b"\x00\x01" + b"\xff" * (k - 3 - len(_SHA256_PREFIX) - len(digest)) + b"\x00" + _SHA256_PREFIX + digest
    if not secrets.compare_digest(em, want):
        raise ValueError("ID token signature does not verify")
    return json.loads(unb64(body_b64))


def host_id():
    if os.path.exists(p("host.json")):
        return read("host.json")["ext_agent_host_id"]
    hid = "urn:uuid:" + str(uuid.uuid4())
    write_private("host.json", {"ext_agent_host_id": hid})
    return hid


def start():
    hid = host_id()
    verifier = b64url(secrets.token_bytes(48))
    pend = {"state": secrets.token_urlsafe(24), "nonce": secrets.token_urlsafe(24),
            "verifier": verifier, "redirect_uri": REDIRECT, "created": time.time()}
    q = {"response_type": "code", "redirect_uri": REDIRECT, "scope": SCOPES, "resource": RESOURCE,
         "state": pend["state"], "nonce": pend["nonce"], "code_challenge_method": "S256",
         "code_challenge": b64url(hashlib.sha256(verifier.encode()).digest()), "ext_agent_host_id": hid}
    if os.path.exists(p("creds.json")):
        c = read("creds.json")
        q["client_id"] = c["client_id"]
        if c.get("email"):
            # login_hint rather than id_token_hint: this URL is printed to a terminal, and
            # OpenAI asks for URLs carrying an ID token to be kept out of logs.
            q["login_hint"] = c["email"]
    else:
        q["client_id"] = "dynamic_agent_client"
        q["agent_name_hint"] = APP_NAME
    pend["client_id"] = q["client_id"]
    write_private("pending.json", pend)
    print("Open this URL in a browser, sign in, and approve ChatGPT plan usage:\n")
    print(AUTH + "?" + urllib.parse.urlencode(q, quote_via=urllib.parse.quote))
    print("\nThen run: python3 signin.py finish  (it asks for the 127.0.0.1:1455 address from the browser)")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, "redirect refused (%s)" % code, headers, fp)


_opener = urllib.request.build_opener(_NoRedirect)


def post_form(url, form):
    req = urllib.request.Request(url, data=urllib.parse.urlencode(form).encode(),
                                 headers={"Content-Type": "application/x-www-form-urlencoded"})
    try:
        with _opener.open(req, timeout=60) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        body = e.read()
        try:
            return e.code, json.loads(body)
        except ValueError:
            return e.code, {"raw": body[:300].decode(errors="replace")}


def finish(callback=None):
    if not os.path.exists(p("pending.json")):
        sys.exit("no sign-in in progress: run `signin.py start` first")
    pend = read("pending.json")
    if time.time() - float(pend.get("created", 0)) > 600:
        os.remove(p("pending.json"))
        sys.exit("that sign-in attempt is over 10 minutes old: run `signin.py start` again")
    if not callback:
        try:
            callback = input("Paste the full 127.0.0.1:1455 address from the browser: ").strip()
        except EOFError:
            sys.exit("no address entered: run `signin.py finish` in a terminal and paste the address when asked")
    qs = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(callback).query))
    if qs.get("state") != pend["state"]:
        sys.exit("state mismatch: start again with `signin.py start`")
    if "error" in qs:
        sys.exit("sign-in was not completed: %s" % qs["error"])
    client_id = pend["client_id"]
    if client_id == "dynamic_agent_client":
        client_id = qs.get("client_id")
        if not client_id:
            sys.exit("registration incomplete: the callback had no issued client_id")
    elif qs.get("client_id") and qs["client_id"] != client_id:
        sys.exit("callback client_id differs from the saved registration: rejected")
    if not qs.get("code"):
        sys.exit("that address has no sign-in code: copy the whole address from the browser")
    status, tok = post_form(TOKEN_URL, {"grant_type": "authorization_code", "client_id": client_id,
                                    "code": qs["code"], "code_verifier": pend["verifier"],
                                    "redirect_uri": pend["redirect_uri"], "resource": RESOURCE})
    if status != 200:
        sys.exit("code exchange failed %s: %s" % (status, {k: v for k, v in tok.items() if "token" not in k}))
    scopes = (tok.get("scope") or "").split()
    if "chatgpt.tokens.use.direct" not in scopes:
        sys.exit("ChatGPT plan usage was not granted (scopes: %s)" % " ".join(scopes))
    claims = verify_rs256(tok["id_token"])
    aud = claims.get("aud")
    checks = {"iss": claims.get("iss") == ISSUER,
              "aud": client_id == aud or (isinstance(aud, list) and client_id in aud),
              "nonce": claims.get("nonce") == pend["nonce"], "exp": claims.get("exp", 0) > time.time()}
    if not all(checks.values()):
        sys.exit("ID token checks failed: %s" % checks)
    with creds_lock():
        if os.path.exists(p("creds.json")):
            old = read("creds.json")
            if old.get("subject") and old["subject"] != claims["sub"]:
                sys.exit("this is a different ChatGPT account from the saved one: move creds.json aside first")
        _save_signin(claims, client_id, tok, scopes)
    os.remove(p("pending.json"))
    print("signed in:", claims.get("email"), "| scopes:", " ".join(sorted(scopes)))


def _save_signin(claims, client_id, tok, scopes):
    write_private("creds.json", {
        "email": claims.get("email"), "issuer": claims["iss"], "subject": claims["sub"],
        "client_id": client_id, "ext_agent_host_id": host_id(), "id_token": tok["id_token"],
        "access_token": tok["access_token"], "refresh_token": tok.get("refresh_token"),
        "token_type": tok.get("token_type", "Bearer"), "expires_in": tok.get("expires_in"),
        "scopes": scopes, "saved_at": time.time()})


def signout():
    """Revoke the renewable session at OpenAI, then clear tokens (keeping the client and host IDs)."""
    if not os.path.exists(p("creds.json")):
        sys.exit("not signed in")
    with creds_lock():
        confirmed = _signout_locked()
    if confirmed:
        print("signed out: the session was revoked at OpenAI and the tokens cleared here")
    else:
        print("tokens cleared here, but OpenAI did not confirm the revocation. To be sure, disconnect "
              "the app in ChatGPT Settings (https://chatgpt.com/settings/usage).")


def _signout_locked():
    c = read("creds.json")
    confirmed = False
    if c.get("refresh_token"):
        try:
            with urllib.request.urlopen(OIDC, timeout=30) as r:
                endpoint = json.loads(r.read())["revocation_endpoint"]
        except (urllib.error.URLError, OSError, ValueError, KeyError):
            endpoint = None
        for attempt in range(3):
            if not endpoint:
                break
            status, _ = post_form(endpoint, {"token": c["refresh_token"], "token_type_hint": "refresh_token",
                                             "client_id": c["client_id"]})
            if status == 200:
                confirmed = True
                break
            if status < 500:
                break
            time.sleep(2 ** attempt)
    for k in ("access_token", "refresh_token", "id_token", "expires_in", "saved_at"):
        c.pop(k, None)
    c["scopes"] = []
    write_private("creds.json", c)
    return confirmed


def status():
    if not os.path.exists(p("creds.json")):
        sys.exit("not signed in: run `signin.py start`")
    c = read("creds.json")
    if not c.get("refresh_token"):
        sys.exit("signed out (client registration kept): run `signin.py start` to sign in again")
    left = float(c.get("saved_at", 0)) + float(c.get("expires_in") or 0) - time.time()
    print("account:", c.get("email"), "| plan usage:", "chatgpt.tokens.use.direct" in c.get("scopes", []),
          "| access token valid for %d min (refreshed automatically)" % max(0, left // 60))


if __name__ == "__main__":
    cmds = {"start": start, "finish": finish, "status": status, "signout": signout}
    if len(sys.argv) < 2 or sys.argv[1] not in cmds:
        sys.exit(__doc__)
    cmds[sys.argv[1]]()
