# Live single sign-on test (Keycloak)

33 of 33 checks passed, 2026-12-31 20:20:32 UTC.

| user | result | role · departments · clearance | sign-in | Q3 revenue answer |
|---|---|---|---|---|
| alice | signed in | manager · finance · confidential | 140 ms | Here is what I found in the sources available to you: - Helix Dynamics … |
| carol | signed in | employee · engineering · internal | 126 ms | I couldn't find information about that in the documents you have access to. … |
| frank | signed in | employee · legal · confidential | 130 ms | I couldn't find information about that in the documents you have access to. … |
| ada | signed in | admin · all (admin) · restricted | 122 ms | Here is what I found in the sources available to you: - Helix Dynamics … |
| mallory | no_access | – | 118 ms | – |

| check | result |
|---|---|
| alice: signed in through the IdP | pass |
| alice: the IdP posted a signed response with RelayState | pass |
| alice: access from IdP groups | pass |
| alice: sees the Q3 revenue | pass |
| alice: logout ends the copilot session (no SAML single logout) | pass |
| alice: copilot session gone | pass |
| carol: signed in through the IdP | pass |
| carol: the IdP posted a signed response with RelayState | pass |
| carol: access from IdP groups | pass |
| carol: does not see the Q3 revenue | pass |
| carol: logout ends the copilot session (no SAML single logout) | pass |
| carol: copilot session gone | pass |
| frank: signed in through the IdP | pass |
| frank: the IdP posted a signed response with RelayState | pass |
| frank: access from IdP groups | pass |
| frank: does not see the Q3 revenue | pass |
| frank: logout ends the copilot session (no SAML single logout) | pass |
| frank: copilot session gone | pass |
| ada: signed in through the IdP | pass |
| ada: the IdP posted a signed response with RelayState | pass |
| ada: access from IdP groups | pass |
| ada: sees the Q3 revenue | pass |
| ada: logout ends the copilot session (no SAML single logout) | pass |
| ada: copilot session gone | pass |
| mallory: refused with no_access | pass |
| mallory: no session | pass |
| saml: a response edited to add a group is refused | pass |
| saml: a response finished in another browser is refused | pass |
| saml: the same response again is refused (one use) | pass |
| saml: no session from any attempt | pass |
| audit: every SSO sign-in recorded | pass |
| audit: refusal recorded with its reason | pass |
| admin users list marks SSO accounts | pass |
