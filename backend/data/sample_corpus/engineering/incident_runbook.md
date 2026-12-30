# Incident Response Runbook

## Severity Levels
SEV1 means a customer-facing outage or data loss. SEV2 means significant degradation with a workaround. SEV3 means minor impact.

## SEV1 Procedure
For a SEV1 incident, page the on-call engineer through PagerDuty within 5 minutes of detection and assign an incident commander.
The incident commander posts a status page update every 30 minutes until resolution.
A blameless postmortem must be published within 5 business days of a SEV1 incident.

## SEV2 Procedure
During a SEV2 the on-call engineer owns the incident, posts updates in the #incidents channel every hour, and escalates to SEV1 if customer impact grows.

## Rolling Back a Deployment
To roll back a failed deployment run deployctl rollback --service <name> --to <previous-tag>, then verify health checks on the service dashboard.
Rollbacks in production require a second engineer to approve the change in the deployment tool.

## Access Requests
Staging environment access is requested with an INFRA ticket in Jira and is approved by the platform team within one business day.
