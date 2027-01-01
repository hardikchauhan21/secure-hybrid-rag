"""Live single sign-on test against a real identity provider, signed in to the way a browser would.

Runs the whole flow over plain HTTP (no browser needed): the copilot's /api/auth/oidc/login, the IdP's
login form (Keycloak's), the callback; then checks each user's access, a question only some of them may
see answered, the audit trail, and logout at the IdP. Then the account lifecycle: the IdP's admin ends one
session and then all of them (back-channel logout), and SCIM deactivates and reactivates a signed-in user. Defaults match the demo realm in deploy/keycloak:

    docker compose -f docker-compose.yml -f docker-compose.sso.yml up -d --build
    python scripts/sso_live_test.py --app http://localhost:8080          # or: make sso-test

With ``--protocol saml`` (docker-compose.saml.yml) the same users sign in over SAML 2.0: the IdP's signed
response is posted from its auto-submitting form, as a browser would. Without a copilot key pair, logout ends only
the copilot session. With ``--saml-sp-cert`` (the certificate of the backend's SAML_SP_PRIVATE_KEY /
SAML_SP_CERTIFICATE, backend started with SAML_REQUIRE_ENCRYPTED_ASSERTIONS=true), the script first sets the IdP's
client to require our signed requests, encrypt assertions to our key and send logout to /api/auth/saml/slo; then
it checks single logout both ways: signing out here ends the IdP session (next sign-in asks for the password), and
signing out at the IdP ends the copilot session (a copied session cookie stops working) but not someone else's.

Exit code 0 only if every check passes. Reports: --out (JSON and Markdown).
"""

from __future__ import annotations

import argparse
import base64
import html
import json
import re
import sys
import time
from pathlib import Path
from urllib.parse import parse_qsl, urljoin, urlparse

import httpx

QUESTION = "What was total revenue in Q3 2026?"
SECRET_FIGURE = "48.2"  # in the confidential finance report: only finance (and admins) may see it
SCENARIOS = [
    {"user": "alice", "expect": "ok", "role": "manager", "departments": ["finance"], "clearance": "confidential",
     "sees_revenue": True},
    {"user": "carol", "expect": "ok", "role": "employee", "departments": ["engineering"], "clearance": "internal",
     "sees_revenue": False},
    {"user": "frank", "expect": "ok", "role": "employee", "departments": ["legal"], "clearance": "confidential",
     "sees_revenue": False},
    {"user": "ada", "expect": "ok", "role": "admin", "departments": [], "clearance": "restricted",
     "sees_revenue": True},
    {"user": "mallory", "expect": "no_access"},
]


def _attrs(tag: str) -> dict[str, str]:
    return {k.lower(): html.unescape(v) for k, v in re.findall(r'([\w:-]+)="([^"]*)"', tag)}


def find_form(page: str, form_id: str | None = None) -> tuple[str, dict[str, str]]:
    """Action and hidden fields (and named buttons) of a form in an HTML page."""
    for match in re.finditer(r"<form\b([^>]*)>(.*?)</form>", page, re.I | re.S):
        attrs = _attrs(match.group(1))
        if form_id and attrs.get("id") != form_id:
            continue
        fields = {}
        for tag in re.findall(r"<(?:input|button)\b[^>]*>", match.group(2), re.I):
            a = _attrs(tag)
            if a.get("name") and (a.get("type", "submit") in ("hidden", "submit") or tag.lower().startswith("<button")):
                fields.setdefault(a["name"], a.get("value", ""))
        return attrs.get("action", ""), fields
    raise RuntimeError(f"no form {form_id or ''} on the page")


class Browser:
    """An HTTP client with a cookie jar that follows nothing by itself, so every hop can be checked."""

    def __init__(self, app: str, timeout: float, protocol: str = "oidc"):
        self.app = app.rstrip("/")
        self.protocol = protocol
        self.http = httpx.Client(timeout=timeout, follow_redirects=False)
        self.hops: list[str] = []

    def get(self, url: str) -> httpx.Response:
        self.hops.append(urlparse(url).netloc + urlparse(url).path)
        return self._browser_rules(self.http.get(url))

    def post(self, url: str, **kwargs) -> httpx.Response:
        self.hops.append(urlparse(url).netloc + urlparse(url).path)
        return self._browser_rules(self.http.post(url, **kwargs))

    def _browser_rules(self, response: httpx.Response) -> httpx.Response:
        # Browsers treat http://localhost and http://127.0.0.1 as secure contexts and send "Secure" cookies
        # there (Keycloak marks its session cookies Secure); Python's cookie jar would not.
        for cookie in self.http.cookies.jar:
            if cookie.secure and cookie.domain.removesuffix(".local") in ("localhost", "127.0.0.1", "[::1]"):
                cookie.secure = False
        return response

    def csrf(self) -> str:
        return self.http.get(f"{self.app}/api/auth/session").json().get("csrf_token") or ""

    def sign_in(self, username: str, password: str) -> dict:
        """Returns {"error": sso_error or None, "callback_params": [...], "idp_prompted": bool}."""
        r = self.get(f"{self.app}/api/auth/{self.protocol}/login")
        if r.status_code != 302:
            return {"error": f"login start: HTTP {r.status_code}"}
        location = r.headers["location"]
        if "sso_error=" in location:
            return {"error": dict(parse_qsl(urlparse(location).query))["sso_error"]}
        r = self.get(location)
        prompted = r.status_code == 200
        if prompted:  # the IdP's login page; without a page, the IdP session was still alive
            action, fields = find_form(r.text, "kc-form-login")
            r = self.post(urljoin(str(r.url), action), data=fields | {"username": username, "password": password})
            if r.status_code != 302 and not (self.protocol == "saml" and "SAMLResponse" in r.text):
                return {"error": "idp_login_failed", "idp_prompted": True}
        if self.protocol == "saml":
            return self._saml_post(r, prompted)
        callback = r.headers["location"]
        r = self.get(callback)
        params = sorted(dict(parse_qsl(urlparse(callback).query)))
        if r.status_code != 303:
            return {"error": f"callback: HTTP {r.status_code}", "callback_params": params}
        error = dict(parse_qsl(urlparse(r.headers["location"]).query)).get("sso_error")
        return {"error": error, "callback_params": params, "idp_prompted": prompted}

    def _saml_post(self, r: httpx.Response, prompted: bool) -> dict:
        """The IdP's page that auto-submits the signed response to the ACS; then /saml/finish."""
        if "SAMLResponse" not in r.text:
            return {"error": f"no SAML response form (HTTP {r.status_code})", "idp_prompted": prompted}
        action, fields = find_form(r.text)
        r = self.post(urljoin(str(r.url), action), data=fields)  # cross-site POST: no SameSite cookie needed
        if r.status_code != 303:
            return {"error": f"acs: HTTP {r.status_code}", "idp_prompted": prompted}
        location = r.headers["location"]
        params = sorted(fields)
        if "sso_error=" not in location:
            r = self.get(urljoin(self.app + "/", location))
            location = r.headers.get("location", "")
        error = dict(parse_qsl(urlparse(location).query)).get("sso_error")
        return {"error": error, "callback_params": params, "idp_prompted": prompted}

    def logout_everywhere(self) -> dict:
        r = self.post(f"{self.app}/api/auth/logout", headers={"X-CSRF-Token": self.csrf()})
        url = r.json().get("logout_url") if r.status_code == 200 else None
        out = {"status": r.status_code, "idp_logout_url": bool(url)}
        if url:
            out["logout_request_signed"] = "Signature=" in url and "SigAlg=" in url
            r = self.get(url)
            if r.status_code == 200:  # "Do you want to log out?" (no id_token_hint is sent)
                action, fields = find_form(r.text)
                r = self.post(urljoin(str(r.url), action), data=fields)
            out["idp_redirect"] = r.headers.get("location")
            if self.protocol == "saml" and (out["idp_redirect"] or "").startswith(f"{self.app}/api/auth/saml/slo"):
                out["idp_answer_signed"] = "Signature=" in out["idp_redirect"]
                r = self.get(out["idp_redirect"])  # the IdP's LogoutResponse, to our single-logout endpoint
                out["slo_status"], out["slo_redirect"] = r.status_code, r.headers.get("location")
        return out


def check(results: list, name: str, ok: bool, detail: str = "") -> bool:
    results.append({"check": name, "ok": bool(ok), "detail": detail})
    print(f"  {'PASS' if ok else 'FAIL'}  {name}" + (f"  ({detail})" if detail else ""))
    return bool(ok)


def keycloak_admin(args) -> httpx.Client | None:
    """An admin client for the IdP's REST API (the demo realm's master admin)."""
    kc = httpx.Client(base_url=args.idp_admin.rstrip("/"), timeout=args.timeout)
    r = kc.post("/realms/master/protocol/openid-connect/token",
                data={"grant_type": "password", "client_id": "admin-cli", "username": args.idp_admin_user,
                      "password": args.idp_admin_password})
    if r.status_code != 200:
        return None
    kc.headers["Authorization"] = f"Bearer {r.json()['access_token']}"
    return kc


def signed_in(b: Browser) -> bool:
    return bool(b.http.get(f"{b.app}/api/auth/session").json()["authenticated"])


def idp_session_of(b: Browser) -> str | None:
    """The IdP session a browser's copilot session came from (the ``isid`` claim of its session cookie)."""
    for cookie in b.http.cookies.jar:
        parts = (cookie.value or "").split(".")
        if len(parts) != 3:
            continue
        try:
            claims = json.loads(base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4)))
        except ValueError:
            continue
        if isinstance(claims, dict) and claims.get("isid"):
            return str(claims["isid"])
    return None


def lifecycle(args, results: list, report: dict) -> None:
    """Back-channel logout from the real IdP, and SCIM deactivation of a real IdP-signed session."""
    print("\nback-channel logout (the IdP ends sessions server to server):")
    kc = keycloak_admin(args)
    if not check(results, "IdP admin API reachable", kc is not None, args.idp_admin):
        return
    laptop, phone = Browser(args.app, args.timeout), Browser(args.app, args.timeout)
    ok = laptop.sign_in("carol", args.password).get("error") is None
    ok = ok and phone.sign_in("carol", args.password).get("error") is None
    if not check(results, "carol signed in on two browsers", ok and signed_in(laptop) and signed_in(phone)):
        return
    realm = f"/admin/realms/{args.realm}"
    carol = kc.get(f"{realm}/users", params={"username": "carol", "exact": "true"}).json()[0]["id"]
    sessions = [s["id"] for s in kc.get(f"{realm}/users/{carol}/sessions").json()]
    check(results, "IdP shows two sessions for carol", len(sessions) == 2, str(len(sessions)))
    # Which IdP session is the laptop's: from its own session token, not the start time (both start in one second)
    laptop_sid = idp_session_of(laptop)
    if not check(results, "the laptop's session names its IdP session", laptop_sid in sessions,
                 str(laptop_sid)[:8]):
        return
    started = time.perf_counter()
    r = kc.delete(f"{realm}/sessions/{laptop_sid}")  # an admin ends the laptop's session at the IdP
    check(results, "IdP admin ended one session", r.status_code == 204, f"HTTP {r.status_code}")
    laptop_out = not signed_in(laptop)
    ms = round((time.perf_counter() - started) * 1000)
    check(results, "that browser's copilot session ended with it", laptop_out, f"{ms} ms after the IdP call")
    check(results, "the other browser stays signed in", signed_in(phone))
    r = kc.post(f"{realm}/users/{carol}/logout")  # "sign out everywhere"
    check(results, "IdP signed carol out everywhere", r.status_code == 204, f"HTTP {r.status_code}")
    check(results, "every copilot session of carol ended", not signed_in(phone))
    report["backchannel_ms"] = ms

    print("\nSCIM deprovisioning (the IdP deactivates an account):")
    scim = httpx.Client(base_url=args.app.rstrip("/") + "/scim/v2", timeout=args.timeout,
                        headers={"Authorization": f"Bearer {args.scim_token}"})
    r = scim.get("/ServiceProviderConfig")
    if not check(results, "SCIM endpoint answers", r.status_code == 200, f"HTTP {r.status_code}"):
        return
    r = scim.get("/Users", params={"filter": 'userName eq "frank@helix.example"'})
    found = r.json().get("Resources", []) if r.status_code == 200 else []
    if found:
        frank = found[0]["id"]
    else:
        r = scim.post("/Users", json={"schemas": ["urn:ietf:params:scim:schemas:core:2.0:User"],
                                      "userName": "frank@helix.example", "active": True, "externalId": "kc-frank"})
        frank = r.json().get("id") if r.status_code == 201 else None
    if not check(results, "frank provisioned (linked) over SCIM", bool(frank)):
        return
    scim.patch(f"/Users/{frank}", json={"Operations": [{"op": "replace", "path": "active", "value": True}]})
    b = Browser(args.app, args.timeout)
    check(results, "frank signs in through the IdP", b.sign_in("frank", args.password).get("error") is None
          and signed_in(b))
    r = scim.patch(f"/Users/{frank}", json={"schemas": ["urn:ietf:params:scim:api:messages:2.0:PatchOp"],
                                            "Operations": [{"op": "Replace", "path": "active", "value": "False"}]})
    check(results, "SCIM PATCH active=false accepted", r.status_code == 200 and r.json().get("active") is False,
          f"HTTP {r.status_code}")
    check(results, "frank's open session ended at once", not signed_in(b))
    again = Browser(args.app, args.timeout)
    check(results, "frank can't sign in while deactivated", again.sign_in("frank", args.password).get("error")
          == "disabled")
    r = scim.patch(f"/Users/{frank}", json={"Operations": [{"op": "replace", "value": {"active": True}}]})
    back = Browser(args.app, args.timeout)
    check(results, "reactivated over SCIM, frank signs in again", r.status_code == 200 and
          back.sign_in("frank", args.password).get("error") is None and signed_in(back))


def saml_attacks(args, results: list) -> None:
    """A real signed response from the IdP, then tampered with, replayed, or finished in another browser."""
    print("\nSAML attacks on a real signed response:")
    b = Browser(args.app, args.timeout, "saml")
    r = b.get(f"{args.app}/api/auth/saml/login")
    r = b.get(r.headers["location"])
    action, fields = find_form(r.text, "kc-form-login")
    r = b.post(urljoin(str(r.url), action), data=fields | {"username": "carol", "password": args.password})
    acs, form = find_form(r.text)
    acs = urljoin(str(r.url), acs)
    xml = base64.b64decode(form["SAMLResponse"]).decode()

    def outcome(response: httpx.Response, browser: Browser) -> str:
        location = response.headers.get("location", "")
        if response.status_code == 303 and "sso_error=" not in location:
            location = browser.get(urljoin(args.app + "/", location)).headers.get("location", "")
        return dict(parse_qsl(urlparse(location).query)).get("sso_error") or "signed in"

    if "EncryptedAssertion" in xml:
        check(results, "saml: the IdP encrypted the assertion (groups unreadable in transit)",
              "/engineering" not in xml and "carol" not in xml)
        values = re.findall(r"<(?:\w+:)?CipherValue>([^<]+)</", xml)
        body = values[-1].strip()  # the assertion's ciphertext (the first is the wrapped key)
        flipped = body[:40] + ("A" if body[40] != "A" else "B") + body[41:]
        tampered = xml.replace(body, flipped)
        r = b.post(acs, data={**form, "SAMLResponse": base64.b64encode(tampered.encode()).decode()})
        check(results, "saml: an encrypted assertion changed in transit is refused", outcome(r, b) == "failed",
              "one ciphertext character changed")
    else:
        promoted = xml.replace("/engineering", "/copilot-admins")
        r = b.post(acs, data={**form, "SAMLResponse": base64.b64encode(promoted.encode()).decode()})
        check(results, "saml: a response edited to add a group is refused", outcome(r, b) == "failed",
              "promoted /engineering to /copilot-admins")
    # login CSRF: a browser that started its own sign-in is made to finish carol's
    attacker = Browser(args.app, args.timeout, "saml")
    attacker.get(f"{args.app}/api/auth/saml/login")
    r = attacker.post(acs, data=form)
    check(results, "saml: a response finished in another browser is refused", outcome(r, attacker) == "failed")
    r = b.post(acs, data=form)
    check(results, "saml: the same response again is refused (one use)", outcome(r, b) == "expired")
    check(results, "saml: no session from any attempt", not b.http.get(f"{args.app}/api/auth/session").json()[
        "authenticated"] and not attacker.http.get(f"{args.app}/api/auth/session").json()["authenticated"])


def configure_saml_client(args, results: list) -> bool:
    """Make the IdP's SAML client require our signed requests, encrypt assertions to our key, and send logout
    messages to our single-logout endpoint (HTTP-Redirect)."""
    print("\nIdP client: signed requests, encrypted assertions, single logout")
    kc = keycloak_admin(args)
    if not check(results, "IdP admin API reachable", kc is not None, args.idp_admin):
        return False
    cert = "".join(line for line in args.saml_sp_cert.read_text().splitlines() if "-----" not in line)
    meta = httpx.get(f"{args.app}/api/auth/saml/metadata", timeout=args.timeout).text
    check(results, "copilot metadata: signed requests and our certificate for signing and encryption",
          'AuthnRequestsSigned="true"' in meta and meta.count(cert) == 2 and "/api/auth/saml/slo" in meta)
    realm = f"/admin/realms/{args.realm}"
    client = kc.get(f"{realm}/clients", params={"clientId": f"{args.app}/api/auth/saml/metadata"}).json()[0]
    client["attributes"].update({
        "saml.client.signature": "true", "saml.signing.certificate": cert,
        "saml.encrypt": "true", "saml.encryption.certificate": cert,
        "saml_single_logout_service_url_redirect": f"{args.app}/api/auth/saml/slo"})
    client["frontchannelLogout"] = True
    return check(results, "IdP client updated", kc.put(f"{realm}/clients/{client['id']}", json=client).status_code
                 == 204)


def saml_idp_logout(args, results: list) -> None:
    """Signing out at the IdP (its own logout page): the IdP sends a signed LogoutRequest through the browser."""
    print("\nsingle logout started at the IdP:")
    alice, carol = Browser(args.app, args.timeout, "saml"), Browser(args.app, args.timeout, "saml")
    ok = alice.sign_in("alice", args.password).get("error") is None
    ok = ok and carol.sign_in("carol", args.password).get("error") is None
    if not check(results, "alice and carol signed in", ok and signed_in(alice) and signed_in(carol)):
        return
    stolen = httpx.Client(timeout=args.timeout, cookies={c.name: c.value for c in alice.http.cookies.jar
                                                         if c.domain.startswith("localhost") or c.domain == ""})
    check(results, "a copy of alice's session cookie works before", stolen.get(
        f"{args.app}/api/auth/session").json()["authenticated"])
    r = alice.get(f"{args.idp_admin}/realms/{args.realm}/protocol/openid-connect/logout")
    action, fields = find_form(r.text)  # Keycloak's "Do you want to log out?"
    r = alice.post(urljoin(str(r.url), action), data=fields)
    to_us = r.headers.get("location", "")
    check(results, "the IdP sends alice's browser a signed LogoutRequest for our single-logout endpoint",
          to_us.startswith(f"{args.app}/api/auth/saml/slo?SAMLRequest=") and "Signature=" in to_us)
    r = alice.get(to_us)
    back = r.headers.get("location", "")
    check(results, "we answer with a signed LogoutResponse to the IdP", r.status_code == 303 and
          "SAMLResponse=" in back and "Signature=" in back and back.startswith(args.idp_admin), str(r.status_code))
    r = alice.get(back)
    check(results, "the IdP accepts our answer and finishes its logout", r.status_code == 200 and
          "kc-form-login" not in r.text and ("logged out" in r.text.lower() or "signed out" in r.text.lower()),
          re.sub(r"\s+", " ", re.findall(r"<title>([^<]*)", r.text)[0] if "<title>" in r.text else "")[:60])
    check(results, "alice's copilot session ended", not signed_in(alice))
    check(results, "the copied cookie stops working too (ended on the server)", not stolen.get(
        f"{args.app}/api/auth/session").json()["authenticated"])
    check(results, "carol stays signed in (another person, another IdP session)", signed_in(carol))


def run(args) -> dict:
    results: list[dict] = []
    users: dict[str, dict] = {}
    if args.protocol == "saml" and args.saml_sp_cert and not configure_saml_client(args, results):
        return {"app": args.app, "passed": 0, "total": len(results), "checks": results, "users": users,
                "ts": time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime())}
    for sc in SCENARIOS:
        user = sc["user"]
        print(f"\n{user}:")
        b = Browser(args.app, args.timeout, args.protocol)
        started = time.perf_counter()
        outcome = b.sign_in(user, args.password)
        ms = round((time.perf_counter() - started) * 1000)
        users[user] = {"outcome": outcome, "sign_in_ms": ms}
        if sc["expect"] != "ok":
            check(results, f"{user}: refused with {sc['expect']}", outcome.get("error") == sc["expect"],
                  str(outcome.get("error")))
            check(results, f"{user}: no session", not b.http.get(f"{args.app}/api/auth/session").json()[
                "authenticated"])
            continue
        if not check(results, f"{user}: signed in through the IdP", outcome.get("error") is None,
                     f"{outcome.get('error') or 'ok'}, {ms} ms"):
            continue
        params = outcome.get("callback_params", [])
        if args.protocol == "saml":
            check(results, f"{user}: the IdP posted a signed response with RelayState",
                  {"SAMLResponse", "RelayState"} <= set(params), ",".join(params))
        else:
            check(results, f"{user}: callback carried code, state and iss",
                  {"code", "state", "iss"} <= set(params), ",".join(params))
        me = b.http.get(f"{args.app}/api/auth/session").json()["user"] or {}
        users[user]["access"] = {k: me.get(k) for k in ("role", "departments", "clearance")}
        expected = {k: sc[k] for k in ("role", "departments", "clearance")}
        check(results, f"{user}: access from IdP groups", users[user]["access"] == expected,
              json.dumps(users[user]["access"]))
        answer = b.http.post(f"{args.app}/api/chat", json={"question": QUESTION},
                             headers={"X-CSRF-Token": b.csrf()}).json().get("answer", "")
        users[user]["answer"] = answer[:300]
        sees = SECRET_FIGURE in answer
        check(results, f"{user}: {'sees' if sc['sees_revenue'] else 'does not see'} the Q3 revenue",
              sees == sc["sees_revenue"], answer[:90].replace("\n", " "))
        logout = b.logout_everywhere()
        users[user]["logout"] = logout
        if args.protocol == "saml" and not args.saml_sp_cert:  # no single logout: only the copilot session ends
            check(results, f"{user}: logout ends the copilot session (no SAML single logout)",
                  logout.get("status") == 200 and not logout.get("idp_logout_url"))
        elif args.protocol == "saml":
            check(results, f"{user}: logout sends the IdP a signed LogoutRequest",
                  bool(logout.get("idp_logout_url") and logout.get("logout_request_signed")))
            check(results, f"{user}: the IdP answers our single-logout endpoint with a signed LogoutResponse",
                  bool(logout.get("idp_answer_signed")) and logout.get("slo_status") == 303
                  and logout.get("slo_redirect") == "/", f"{logout.get('slo_status')} → {logout.get('slo_redirect')}")
        else:
            check(results, f"{user}: logout ends the IdP session too", logout.get("idp_logout_url") and
                  (logout.get("idp_redirect") or "").startswith(args.app.rstrip("/")),
                  str(logout.get("idp_redirect")))
        check(results, f"{user}: copilot session gone", not b.http.get(f"{args.app}/api/auth/session").json()[
            "authenticated"])
        if args.protocol == "saml" and not args.saml_sp_cert:
            continue
        again = Browser(args.app, args.timeout, args.protocol)
        again.http.cookies = b.http.cookies  # same browser
        r = again.get(f"{args.app}/api/auth/{args.protocol}/login")
        if r.status_code == 302:
            r = again.get(r.headers["location"])
        check(results, f"{user}: next sign-in asks for the password again", r.status_code == 200 and
              "kc-form-login" in r.text, f"answered {r.status_code}")

    extra: dict = {}
    if args.protocol == "saml":
        saml_attacks(args, results)
        if args.saml_sp_cert:
            saml_idp_logout(args, results)
    elif not args.skip_lifecycle:
        lifecycle(args, results, extra)

    print("\naudit trail (as the admin, with a password):")
    admin = httpx.Client(timeout=args.timeout)
    r = admin.post(f"{args.app}/api/auth/login", json={"email": "admin@helix.example", "password": args.password})
    if r.status_code == 200:
        h = {"Authorization": f"Bearer {r.json()['access_token']}"}
        events = {}
        for kind in ("sso_login", "sso_login_failed", "sso_access_changed", "sso_backchannel_logout",
                     "scim_user_deactivated", "sso_single_logout", "sso_idp_logout_answered"):
            events[kind] = admin.get(f"{args.app}/api/admin/audit", params={"event_type": kind, "limit": 500},
                                     headers=h).json()
        logins = {e["user_email"] for e in events["sso_login"]
                  if e["details"].get("protocol", "oidc") == args.protocol}
        check(results, "audit: every SSO sign-in recorded",
              {"alice@helix.example", "carol@helix.example", "frank@helix.example", "admin@helix.example"} <= logins)
        reasons = [e["details"].get("reason", "") for e in events["sso_login_failed"]]
        check(results, "audit: refusal recorded with its reason",
              any("contractors" in r for r in reasons), reasons[0][:90] if reasons else "none")
        if not args.skip_lifecycle and args.protocol == "oidc":
            ended = [e for e in events["sso_backchannel_logout"] if e["user_email"] == "carol@helix.example"]
            check(results, "audit: back-channel logouts recorded", {e["details"].get("ended") for e in ended}
                  >= {"session"}, json.dumps([e["details"].get("ended") for e in ended][:4]))
            check(results, "audit: SCIM deactivation recorded", any(
                e["user_email"] == "frank@helix.example" for e in events["scim_user_deactivated"]))
        if args.protocol == "saml" and args.saml_sp_cert:
            ended = [e["details"].get("scope") for e in events["sso_single_logout"]
                     if e["user_email"] == "alice@helix.example"]
            check(results, "audit: single logout from the IdP recorded", "session" in ended, json.dumps(ended[:3]))
            answered = [(e["details"].get("status"), e["details"].get("signed"))
                        for e in events["sso_idp_logout_answered"]]
            check(results, "audit: the IdP's logout answers recorded (Success, signed)",
                  len(answered) >= 4 and all(a == ("Success", True) for a in answered), f"{len(answered)} answers")
        listing = {u["email"]: u for u in admin.get(f"{args.app}/api/admin/users", headers=h).json()}
        check(results, "admin users list marks SSO accounts", listing.get("frank@helix.example", {}).get("sso") is True,
              json.dumps(listing.get("frank@helix.example", {}).get("sso_groups")))
    else:
        check(results, "audit: admin password sign-in for the checks", False, f"HTTP {r.status_code}")

    passed = sum(r["ok"] for r in results)
    print(f"\n{passed}/{len(results)} checks passed")
    return {**extra, "app": args.app, "question": QUESTION, "passed": passed, "total": len(results), "checks": results,
            "users": users, "ts": time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime())}


def write_report(report: dict, out: Path, idp: str) -> None:
    out.mkdir(parents=True, exist_ok=True)
    (out / "sso_live_test.json").write_text(json.dumps(report, indent=2) + "\n")
    lines = [f"# Live single sign-on test ({idp})", "",
             f"{report['passed']} of {report['total']} checks passed, {report['ts']}.", "",
             "| user | result | role · departments · clearance | sign-in | Q3 revenue answer |", "|---|---|---|---|---|"]
    def departments(access: dict) -> str:
        if access["role"] == "admin":
            return "all (admin)"
        return ", ".join(access["departments"]) or "company-wide only"

    for user, u in report["users"].items():
        access = u.get("access")
        acc = f"{access['role']} · {departments(access)} · {access['clearance']}" if access else "–"
        answer = " ".join((u.get("answer") or "").replace("|", "/").split())
        answer = (answer[:77].rsplit(" ", 1)[0] + " …" if len(answer) > 80 else answer) or "–"
        result = u["outcome"].get("error") or "signed in"
        lines.append(f"| {user} | {result} | {acc} | {u['sign_in_ms']} ms | {answer} |")
    lines += ["", "| check | result |", "|---|---|"]
    lines += [f"| {c['check']} | {'pass' if c['ok'] else '**FAIL**'} |" for c in report["checks"]]
    (out / "sso_live_test.md").write_text("\n".join(lines) + "\n")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--app", default="http://localhost:8080", help="the copilot, as the browser sees it")
    ap.add_argument("--password", default="demo1234", help="the demo realm's password for every user")
    ap.add_argument("--timeout", type=float, default=60.0)
    ap.add_argument("--idp", default="Keycloak", help="name for the report")
    ap.add_argument("--out", type=Path, default=None, help="write sso_live_test.{json,md} here")
    ap.add_argument("--idp-admin", default="http://localhost:8180", help="Keycloak, for its admin REST API")
    ap.add_argument("--idp-admin-user", default="admin")
    ap.add_argument("--idp-admin-password", default="admin")
    ap.add_argument("--realm", default="helix")
    ap.add_argument("--scim-token", default="helix-demo-scim-token-0123456789abcdef",
                    help="SCIM_TOKEN of the stack (docker-compose.sso.yml's demo value)")
    ap.add_argument("--skip-lifecycle", action="store_true", help="skip back-channel logout and SCIM checks")
    ap.add_argument("--protocol", choices=("oidc", "saml"), default="oidc",
                    help="saml: the docker-compose.saml.yml stack")
    ap.add_argument("--saml-sp-cert", type=Path, default=None,
                    help="the backend's SAML_SP_CERTIFICATE (PEM file): also check signed requests, encrypted "
                         "assertions and single logout")
    args = ap.parse_args()
    report = run(args)
    if args.out:
        write_report(report, args.out, args.idp)
    return 0 if report["passed"] == report["total"] else 1


if __name__ == "__main__":
    sys.exit(main())
