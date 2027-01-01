# Live single sign-on test (Keycloak)

55 of 55 checks passed, 2027-01-01 03:20:07 UTC.

| user | result | role · departments · clearance | sign-in | Q3 revenue answer |
|---|---|---|---|---|
| alice | signed in | manager · finance · confidential | 887 ms | Here is what I found in the sources available to you: - Helix Dynamics … |
| carol | signed in | employee · engineering · internal | 151 ms | I couldn't find information about that in the documents you have access to. … |
| frank | signed in | employee · legal · confidential | 147 ms | I couldn't find information about that in the documents you have access to. … |
| ada | signed in | admin · all (admin) · restricted | 146 ms | Here is what I found in the sources available to you: - Helix Dynamics … |
| mallory | no_access | – | 136 ms | – |

| check | result |
|---|---|
| IdP admin API reachable | pass |
| copilot metadata: signed requests and our certificate for signing and encryption | pass |
| IdP client updated | pass |
| alice: signed in through the IdP | pass |
| alice: the IdP posted a signed response with RelayState | pass |
| alice: access from IdP groups | pass |
| alice: sees the Q3 revenue | pass |
| alice: logout sends the IdP a signed LogoutRequest | pass |
| alice: the IdP answers our single-logout endpoint with a signed LogoutResponse | pass |
| alice: copilot session gone | pass |
| alice: next sign-in asks for the password again | pass |
| carol: signed in through the IdP | pass |
| carol: the IdP posted a signed response with RelayState | pass |
| carol: access from IdP groups | pass |
| carol: does not see the Q3 revenue | pass |
| carol: logout sends the IdP a signed LogoutRequest | pass |
| carol: the IdP answers our single-logout endpoint with a signed LogoutResponse | pass |
| carol: copilot session gone | pass |
| carol: next sign-in asks for the password again | pass |
| frank: signed in through the IdP | pass |
| frank: the IdP posted a signed response with RelayState | pass |
| frank: access from IdP groups | pass |
| frank: does not see the Q3 revenue | pass |
| frank: logout sends the IdP a signed LogoutRequest | pass |
| frank: the IdP answers our single-logout endpoint with a signed LogoutResponse | pass |
| frank: copilot session gone | pass |
| frank: next sign-in asks for the password again | pass |
| ada: signed in through the IdP | pass |
| ada: the IdP posted a signed response with RelayState | pass |
| ada: access from IdP groups | pass |
| ada: sees the Q3 revenue | pass |
| ada: logout sends the IdP a signed LogoutRequest | pass |
| ada: the IdP answers our single-logout endpoint with a signed LogoutResponse | pass |
| ada: copilot session gone | pass |
| ada: next sign-in asks for the password again | pass |
| mallory: refused with no_access | pass |
| mallory: no session | pass |
| saml: the IdP encrypted the assertion (groups unreadable in transit) | pass |
| saml: an encrypted assertion changed in transit is refused | pass |
| saml: a response finished in another browser is refused | pass |
| saml: the same response again is refused (one use) | pass |
| saml: no session from any attempt | pass |
| alice and carol signed in | pass |
| a copy of alice's session cookie works before | pass |
| the IdP sends alice's browser a signed LogoutRequest for our single-logout endpoint | pass |
| we answer with a signed LogoutResponse to the IdP | pass |
| the IdP accepts our answer and finishes its logout | pass |
| alice's copilot session ended | pass |
| the copied cookie stops working too (ended on the server) | pass |
| carol stays signed in (another person, another IdP session) | pass |
| audit: every SSO sign-in recorded | pass |
| audit: refusal recorded with its reason | pass |
| audit: single logout from the IdP recorded | pass |
| audit: the IdP's logout answers recorded (Success, signed) | pass |
| admin users list marks SSO accounts | pass |
