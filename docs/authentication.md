---
title: Authentication & RBAC
nav_order: 6
---

# Authentication and roles
{: .no_toc }

1. TOC
{:toc}

The web UI supports **local users**, **OpenID Connect**, or both at once. Every user has exactly one role:

| Role | Can |
|---|---|
| `viewer` | see status, records and logs |
| `operator` | the above, plus trigger a sync |
| `admin` | the above, plus add, edit and remove UI-managed records |
| `none` | nothing (used to deny access) |

## No sign-in (default)

With neither `WEBUI_USERS` nor `OIDC_ISSUER` set, there is no login. Everyone who can reach the UI gets the `ANONYMOUS_ROLE`, which defaults to `operator`: read-only access plus *Sync now*. Use this only on a trusted network or behind an authenticating proxy.

To manage records without sign-in (for example behind Authelia/oauth2-proxy forward auth), set `ANONYMOUS_ROLE=admin`. cf-ddns logs a warning at startup when you do.

As soon as any sign-in method is configured, `ANONYMOUS_ROLE` defaults to `none` and visitors are sent to the sign-in page.

## Local users

```sh
WEBUI_USERS="alice:correct-horse:admin, bob:battery-staple:operator, grafana:s3cret:viewer"
```

- The format is `user:password[:role]`, with entries separated by commas or new lines. Without a role, the user is an `admin`.
- Passwords may contain `:`. The last field is only treated as the role if it is a valid role name.
- **Use hashed passwords** for anything long-lived:

  ```sh
  echo -n 'correct-horse' | docker run --rm -i ghcr.io/nikpcenicni/cf-ddns hash-password
  ```

  The output looks like `pbkdf2_sha256$600000$<salt>$<hash>` and goes in place of the password.
- Keep `WEBUI_USERS` in a Secret, or point `WEBUI_USERS_FILE` at a mounted file.
- Local users can sign in with the login form, or use HTTP basic auth on the API (`curl -u bob:battery-staple …`).
- After 10 failed attempts within 5 minutes, sign-in for that user name is blocked for the rest of the 5-minute window.

## OpenID Connect

cf-ddns uses the authorization code flow with PKCE, `state` and `nonce`. ID token signatures are checked against the provider's JWKS for RS256/RS384/RS512, or with the client secret for HS256/384/512. Tokens signed with other algorithms (ES256, PS256, EdDSA) are accepted because they come straight from the token endpoint over TLS, which the OIDC specification allows. Issuer, audience, expiry and nonce are always checked.

### Minimum configuration

```sh
PUBLIC_URL=https://ddns.example.com
OIDC_ISSUER=https://auth.example.com/…       # the issuer, without /.well-known/…
OIDC_CLIENT_ID=cf-ddns
OIDC_CLIENT_SECRET=…                          # omit for a public client
OIDC_SCOPES=openid profile email groups
RBAC_BINDINGS=group:ddns-admins=admin, *=viewer
```

In your provider, create a client of type *confidential* (or *public*, with PKCE) and set:

- **Redirect URI:** `https://ddns.example.com/auth/callback`
- **Post-logout redirect URI:** `https://ddns.example.com/auth/login?logged_out=1`

If OIDC is the only sign-in method, `/auth/login` sends users straight to the provider. With local users as well, the login page shows a *Sign in with …* button above the password form. That is useful as a break-glass admin when the provider is down.

Signing out ends the cf-ddns session. If the provider advertises an `end_session_endpoint`, the browser is also sent there to end the provider session.

### Role bindings (`RBAC_BINDINGS`)

A comma-, semicolon- or newline-separated list of `subject=role`:

| Subject | Matches |
|---|---|
| `group:<name>` | a value in the groups claim (`OIDC_GROUPS_CLAIM`, default `groups`) |
| `user:<name>` | the user name (`OIDC_USERNAME_CLAIM`, default `preferred_username`) |
| `email:<address>` | the `email` claim (case-insensitive) |
| `sub:<id>` | the subject identifier |
| `*` | every signed-in user |

When several bindings match, the **highest** role wins. If none match, the user gets `RBAC_DEFAULT_ROLE` (default `none`) and sees a "no access" page. Roles are worked out at sign-in, so after changing a user's groups they need to sign in again.

```sh
RBAC_BINDINGS="
  group:ddns-admins=admin
  group:ddns-operators=operator
  email:boss@example.com=admin
  *=viewer
"
```

If the ID token doesn't include the groups claim, cf-ddns also asks the provider's userinfo endpoint.

### Provider examples

<details markdown="1">
<summary><strong>Authentik</strong></summary>

1. *Applications → Providers → Create → OAuth2/OpenID Provider*. Client type *Confidential*, redirect URI `https://ddns.example.com/auth/callback`.
2. Make sure the scope mappings include `openid`, `email`, `profile`. Authentik's `profile` scope already contains `groups`.
3. Create an *Application* with slug `cf-ddns` using that provider.

```sh
OIDC_ISSUER=https://auth.example.com/application/o/cf-ddns/
OIDC_SCOPES=openid profile email
OIDC_PROVIDER_NAME=Authentik
RBAC_BINDINGS=group:authentik Admins=admin, group:ddns=operator
```
</details>

<details markdown="1">
<summary><strong>Keycloak</strong></summary>

1. *Clients → Create client*, OpenID Connect, *Client authentication* on, valid redirect URI `https://ddns.example.com/auth/callback`.
2. Group claims: *Client scopes → Create* `groups`, then add a *Group Membership* mapper with token claim name `groups` and *Full group path* off. Add the scope to the client as *Default*.

```sh
OIDC_ISSUER=https://keycloak.example.com/realms/home
OIDC_SCOPES=openid profile email
OIDC_PROVIDER_NAME=Keycloak
RBAC_BINDINGS=group:ddns-admins=admin, *=viewer
```

To use client roles instead of groups, map them to a claim and set `OIDC_GROUPS_CLAIM` to that claim's name.
</details>

<details markdown="1">
<summary><strong>Authelia</strong></summary>

```yaml
identity_providers:
  oidc:
    clients:
      - client_id: cf-ddns
        client_name: cf-ddns
        client_secret: '$pbkdf2-sha512$...'   # hashed, as Authelia requires
        authorization_policy: two_factor
        redirect_uris: [https://ddns.example.com/auth/callback]
        scopes: [openid, profile, email, groups]
        token_endpoint_auth_method: client_secret_basic
```

```sh
OIDC_ISSUER=https://auth.example.com
OIDC_SCOPES=openid profile email groups
RBAC_BINDINGS=group:admins=admin, *=viewer
```
</details>

<details markdown="1">
<summary><strong>Microsoft Entra ID</strong></summary>

1. *App registrations → New registration*, web redirect URI `https://ddns.example.com/auth/callback`. Create a client secret.
2. Either define **App roles** (`ddns.admin`, …) and assign them to users, or add a *groups* claim under *Token configuration*. Entra sends group object IDs.

```sh
OIDC_ISSUER=https://login.microsoftonline.com/<tenant-id>/v2.0
OIDC_GROUPS_CLAIM=roles                      # when using app roles
OIDC_USERNAME_CLAIM=preferred_username
RBAC_BINDINGS=group:ddns.admin=admin, group:ddns.viewer=viewer
```
</details>

<details markdown="1">
<summary><strong>Google</strong></summary>

Google has no groups claim. Bind by email instead:

```sh
OIDC_ISSUER=https://accounts.google.com
OIDC_USERNAME_CLAIM=email
RBAC_BINDINGS=email:me@gmail.com=admin, email:partner@gmail.com=viewer
```
</details>

<details markdown="1">
<summary><strong>Zitadel, Pocket ID, Kanidm, Dex, GitLab…</strong></summary>

Any provider that publishes `/.well-known/openid-configuration` works. Set `OIDC_ISSUER` to the exact `issuer` value in that document; cf-ddns refuses to start sign-in if they differ. Set `OIDC_GROUPS_CLAIM` to wherever the provider puts groups or roles.
</details>

## API clients

Scripts can call the [HTTP API](api) with HTTP basic auth as a local user, for example a `viewer` user for read-only access. OIDC bearer tokens are not accepted on the API.
