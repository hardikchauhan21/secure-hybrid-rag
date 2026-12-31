# Live single sign-on test (Keycloak)

51 of 51 checks passed, 2026-12-31 17:28:54 UTC.

| user | result | role · departments · clearance | sign-in | Q3 revenue answer |
|---|---|---|---|---|
| alice | signed in | manager · finance · confidential | 152 ms | Here is what I found in the sources available to you: - Helix Dynamics … |
| carol | signed in | employee · engineering · internal | 159 ms | I couldn't find information about that in the documents you have access to. … |
| frank | signed in | employee · legal · confidential | 138 ms | I couldn't find information about that in the documents you have access to. … |
| ada | signed in | admin · all (admin) · restricted | 177 ms | Here is what I found in the sources available to you: - Helix Dynamics … |
| mallory | no_access | – | 127 ms | – |

| check | result |
|---|---|
| alice: signed in through the IdP | pass |
| alice: callback carried code, state and iss | pass |
| alice: access from IdP groups | pass |
| alice: sees the Q3 revenue | pass |
| alice: logout ends the IdP session too | pass |
| alice: copilot session gone | pass |
| alice: next sign-in asks for the password again | pass |
| carol: signed in through the IdP | pass |
| carol: callback carried code, state and iss | pass |
| carol: access from IdP groups | pass |
| carol: does not see the Q3 revenue | pass |
| carol: logout ends the IdP session too | pass |
| carol: copilot session gone | pass |
| carol: next sign-in asks for the password again | pass |
| frank: signed in through the IdP | pass |
| frank: callback carried code, state and iss | pass |
| frank: access from IdP groups | pass |
| frank: does not see the Q3 revenue | pass |
| frank: logout ends the IdP session too | pass |
| frank: copilot session gone | pass |
| frank: next sign-in asks for the password again | pass |
| ada: signed in through the IdP | pass |
| ada: callback carried code, state and iss | pass |
| ada: access from IdP groups | pass |
| ada: sees the Q3 revenue | pass |
| ada: logout ends the IdP session too | pass |
| ada: copilot session gone | pass |
| ada: next sign-in asks for the password again | pass |
| mallory: refused with no_access | pass |
| mallory: no session | pass |
| IdP admin API reachable | pass |
| carol signed in on two browsers | pass |
| IdP shows two sessions for carol | pass |
| the laptop's session names its IdP session | pass |
| IdP admin ended one session | pass |
| that browser's copilot session ended with it | pass |
| the other browser stays signed in | pass |
| IdP signed carol out everywhere | pass |
| every copilot session of carol ended | pass |
| SCIM endpoint answers | pass |
| frank provisioned (linked) over SCIM | pass |
| frank signs in through the IdP | pass |
| SCIM PATCH active=false accepted | pass |
| frank's open session ended at once | pass |
| frank can't sign in while deactivated | pass |
| reactivated over SCIM, frank signs in again | pass |
| audit: every SSO sign-in recorded | pass |
| audit: refusal recorded with its reason | pass |
| audit: back-channel logouts recorded | pass |
| audit: SCIM deactivation recorded | pass |
| admin users list marks SSO accounts | pass |
