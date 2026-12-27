# Authentication

Credentials are resolved in this order: the `JMAPVAULT_PASSWORD` environment
variable (`JMAPVAULT_TOKEN` when `auth = "bearer"`), then `password_command`,
then the keyring. `backup --all-profiles` ignores the two variables when there
are several profiles, so one server's secret is never sent to another; use
`password_command` or the keyring there. Secrets are never written to the
backup directory.

`init --store-in-keyring` stores the secret in the system keyring (service
`jmapvault`, username `<user>@<server host>`, or just `<user>` when the
profile has no `server`), so the same login on two servers keeps two
secrets. A secret that an earlier version stored under the bare `user` for a
profile with a `server` is no longer read: run `auth set` (or `auth login` for
OAuth2) once. To store or replace it later, run
`jmapvault --profile personal auth set` (prompts, hidden) or pipe it in with
`--stdin`. Both warn when the profile has a `password_command`, since it wins
over the keyring: remove it to use the stored secret.
`jmapvault --profile personal auth test` checks the credentials.

## OAuth2

With `auth = "oauth2"` there is no password. Authorize once, then scheduled
runs use the stored token and refresh it on their own:

```sh
jmapvault --profile personal auth login    # prints a URL and a user code
jmapvault --profile personal auth logout   # deletes the stored token
```

`auth login` runs the device flow by default (open the URL on any device and
enter the code; nothing needs to run a browser on the backup host). With
`flow = "browser"` it opens a browser and listens for the redirect on
127.0.0.1 (PKCE). The access token, refresh token and expiry are stored as
JSON in the keyring (service `jmapvault-oauth`, same username as above), and a
refreshed token is written back automatically. Tokens are never printed or
written to the backup directory. `auth set` does not apply to OAuth2
profiles. If the refresh token is revoked or expires, the run exits 2 and
asks you to run `jmapvault auth login` again.

The authorization server is discovered from the JMAP server (RFC 9728 then
RFC 8414) unless `issuer` is set. Without `client_id` the client registers
itself dynamically (RFC 7591), which the server must support.
