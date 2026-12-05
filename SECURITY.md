# Security policy

## Reporting a vulnerability

Please do not open a public issue. Report it privately through GitHub: the repository's
**Security** tab, **Report a vulnerability**. Include what you found, how to reproduce
it and what it lets an attacker do.

You should get a reply within a week. Once a fix is out, the advisory is published with
credit to you, unless you would rather stay anonymous.

## Scope

In scope: this repository's code, and the demo at https://quanttrade-ten.vercel.app
and https://quanttrade-api-k8n6.onrender.com.

When testing the demo, use accounts you created, do not access or change other users'
data, and do not run load or denial-of-service tests: it runs on free plans shared with
real users.

## Supported versions

Only the latest release on `main` receives fixes.

## Note

QuantTrade is a paper-trading system and never handles real money or broker
credentials. Accounts hold an email address, a password hash and paper-trading data.
