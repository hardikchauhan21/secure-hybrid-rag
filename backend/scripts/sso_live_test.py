"""Live single sign-on test against a real identity provider, signed in to the way a browser would.

Runs the whole flow over plain HTTP (no browser needed): the copilot's /api/auth/oidc/login, the IdP's
login form (Keycloak's), the callback; then checks each user's access, a question only some of them may
see answered, the audit trail, and logout at the IdP. Defaults match the demo realm in deploy/keycloak:

    docker compose -f docker-compose.yml -f docker-compose.sso.yml up -d --build
    python scripts/sso_live_test.py --app http://localhost:8080          # or: make sso-test

Exit code 0 only if every check passes. Reports: --out (JSON and Markdown).
"""

from __future__ import annotations

import argparse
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

    def __init__(self, app: str, timeout: float):
        self.app = app.rstrip("/")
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
        r = self.get(f"{self.app}/api/auth/oidc/login")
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
            if r.status_code != 302:
                return {"error": "idp_login_failed", "idp_prompted": True}
        callback = r.headers["location"]
        r = self.get(callback)
        params = sorted(dict(parse_qsl(urlparse(callback).query)))
        if r.status_code != 303:
            return {"error": f"callback: HTTP {r.status_code}", "callback_params": params}
        error = dict(parse_qsl(urlparse(r.headers["location"]).query)).get("sso_error")
        return {"error": error, "callback_params": params, "idp_prompted": prompted}

    def logout_everywhere(self) -> dict:
        r = self.post(f"{self.app}/api/auth/logout", headers={"X-CSRF-Token": self.csrf()})
        url = r.json().get("logout_url") if r.status_code == 200 else None
        out = {"status": r.status_code, "idp_logout_url": bool(url)}
        if url:
            r = self.get(url)
            if r.status_code == 200:  # "Do you want to log out?" (no id_token_hint is sent)
                action, fields = find_form(r.text)
                r = self.post(urljoin(str(r.url), action), data=fields)
            out["idp_redirect"] = r.headers.get("location")
        return out


def check(results: list, name: str, ok: bool, detail: str = "") -> bool:
    results.append({"check": name, "ok": bool(ok), "detail": detail})
    print(f"  {'PASS' if ok else 'FAIL'}  {name}" + (f"  ({detail})" if detail else ""))
    return bool(ok)


def run(args) -> dict:
    results: list[dict] = []
    users: dict[str, dict] = {}
    for sc in SCENARIOS:
        user = sc["user"]
        print(f"\n{user}:")
        b = Browser(args.app, args.timeout)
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
        check(results, f"{user}: logout ends the IdP session too", logout.get("idp_logout_url") and
              (logout.get("idp_redirect") or "").startswith(args.app.rstrip("/")), str(logout.get("idp_redirect")))
        check(results, f"{user}: copilot session gone", not b.http.get(f"{args.app}/api/auth/session").json()[
            "authenticated"])
        again = Browser(args.app, args.timeout)
        again.http.cookies = b.http.cookies  # same browser
        r = again.get(f"{args.app}/api/auth/oidc/login")
        if r.status_code == 302:
            r = again.get(r.headers["location"])
        check(results, f"{user}: next sign-in asks for the password again", r.status_code == 200 and
              "kc-form-login" in r.text, f"answered {r.status_code}")

    print("\naudit trail (as the admin, with a password):")
    admin = httpx.Client(timeout=args.timeout)
    r = admin.post(f"{args.app}/api/auth/login", json={"email": "admin@helix.example", "password": args.password})
    if r.status_code == 200:
        h = {"Authorization": f"Bearer {r.json()['access_token']}"}
        events = {}
        for kind in ("sso_login", "sso_login_failed", "sso_access_changed"):
            events[kind] = admin.get(f"{args.app}/api/admin/audit", params={"event_type": kind, "limit": 500},
                                     headers=h).json()
        logins = {e["user_email"] for e in events["sso_login"]}
        check(results, "audit: every SSO sign-in recorded",
              {"alice@helix.example", "carol@helix.example", "frank@helix.example", "admin@helix.example"} <= logins)
        reasons = [e["details"].get("reason", "") for e in events["sso_login_failed"]]
        check(results, "audit: refusal recorded with its reason",
              any("contractors" in r for r in reasons), reasons[0][:90] if reasons else "none")
        listing = {u["email"]: u for u in admin.get(f"{args.app}/api/admin/users", headers=h).json()}
        check(results, "admin users list marks SSO accounts", listing.get("frank@helix.example", {}).get("sso") is True,
              json.dumps(listing.get("frank@helix.example", {}).get("sso_groups")))
    else:
        check(results, "audit: admin password sign-in for the checks", False, f"HTTP {r.status_code}")

    passed = sum(r["ok"] for r in results)
    print(f"\n{passed}/{len(results)} checks passed")
    return {"app": args.app, "question": QUESTION, "passed": passed, "total": len(results), "checks": results,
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
    args = ap.parse_args()
    report = run(args)
    if args.out:
        write_report(report, args.out, args.idp)
    return 0 if report["passed"] == report["total"] else 1


if __name__ == "__main__":
    sys.exit(main())
