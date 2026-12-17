# Security policy

## Reporting a vulnerability

Email **security@liddie.io** with a description, the affected version and steps to reproduce. Please do not open a public issue or pull request for a security problem.

We acknowledge reports promptly and keep you informed until the issue is resolved.

## Handling your credentials

- Keep your secret API key (`lid_live_...`) and your webhook secret on the server only, in environment variables or a secrets manager. Never ship them to a browser or a mobile app, and never commit them.
- Use a separate key for each deployment, with only the scopes it needs. Add an IP allowlist in the dashboard.
- If a key or secret leaks, revoke or rotate it in the dashboard immediately.
