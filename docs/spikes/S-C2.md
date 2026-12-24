# Spike S-C2: Cognito custom claim, and one email in two tenants

Date: 2026-12-23. Ticket: E1-T12.

**Nothing was run.** Every fact below comes from official AWS documentation, accessed 2026-12-23, and
is `UNVERIFIED (docs only)`: there is no AWS account to run a user pool in. "Inference" marks what
the docs do not say outright.

Threshold: `custom:tenant_id` and `custom:role` are readable from the token the api verifies, and the
behaviour for the same email is known.

Verdict: PASS (docs only, not run)

The ID token carries both claims according to the docs. The same-email outcome is documented for
email as username and email as alias; for distinct usernames with no alias it is only an inference.

Token for E1-T4: ID token. The api checks signature (RS256, cached JWKS), `iss`, `aud` (the app client ID), `token_use=id` and `exp`, then reads `custom:tenant_id`. It accepts RS256 only and never trusts the
header's `alg`. A missing or empty `custom:tenant_id` means `UNAUTHENTICATED`. Entitlements come from
the DB, not from the token (arch 8.2 item 3).

This agrees with arch `deep-dive/08-security-and-privacy.md` 8.2 and `06-interfaces-and-contracts.md` 6.1.

Fallback: the claim is only in the ID token by default, so E1-T4 verifies the ID token (`token_use=id`, `aud`); one firm per email (D27) stays.

## Claims

| Claim | ID token | Access token |
|-------|----------|--------------|
| `custom:tenant_id` | yes | no (default) |
| `custom:role` | yes | no (default) |
| `token_use` | `id` | `access` |
| `aud` | app client ID | absent, unless a resource binding was requested (then the API URL) |
| `client_id` | not in the documented default payload | app client ID |

- Sources, accessed 2026-12-23, `UNVERIFIED (docs only)`:
  [ID token][id], [access token][at], [pre token generation][ptg], [troubleshooting][ts],
  [verifying a JWT][jwt], [user attributes][attr].
- Custom claims are named `custom:<name>`, and their values are strings ([ID token][id]).
- The app client needs read access to the attributes. A new client gets read and write on all
  attributes; what an older client gets for a new attribute is unclear in the docs, so set
  `ReadAttributes` explicitly ([user attributes][attr]).
- "No custom claim in the access token" is read from the default payload ([access token][at], which
  calls itself not exhaustive) and the claims table of [pre token generation][ptg], where `custom:`
  attributes default to the ID token. No sentence says it outright.
- Adding claims to the access token needs a pre token generation Lambda with a `V2_0` or `V3_0`
  event, on the Essentials or Plus plan ([pre token generation][ptg]). Whether it can add a claim
  named exactly `custom:tenant_id` there is not confirmed in the docs.
- `iss` format: `https://cognito-idp.<Region>.amazonaws.com/<userPoolId>`, in both tokens. A pool can
  use an updated (multi-Region) issuer instead, so compare with the pool's configured issuer
  ([ID token][id]).
- JWKS URL: `https://cognito-idp.<Region>.amazonaws.com/<userPoolId>/.well-known/jwks.json`. Tokens
  are signed RS256; cache the keys by `kid` ([verifying a JWT][jwt]).

## Same email in two tenants

Cognito has no tenant concept here: the tenant is only an attribute, so uniqueness is decided by the
pool's sign-in setup (inference). `AdminCreateUser` is the path that matters (no self sign-up).

| Sign-in setup | Second user with the same email | Documented? |
|---------------|---------------------------------|-------------|
| Email as username (`UsernameAttributes=email`) | refused for the same letter case (docs only): `UsernameExistsException` (`User account already exists`) | yes ([troubleshooting][ts], [AdminCreateUser][acu]) |
| Email alias (`AliasAttributes=email`), `email_verified=true`, `ForceAliasCreation` false (default) | refused for the same letter case (docs only): `AliasExistsException` | yes ([AdminCreateUser][acu]) |
| Email alias, `email_verified=true`, `ForceAliasCreation` true | succeeds; the alias moves to the new user | yes ([AdminCreateUser][acu]) |
| Email alias, email not verified | succeeds | inference from "verified in only one account" ([user attributes][attr]); not found in docs |
| Distinct usernames, no alias | succeeds, no error | inference: only usernames, alias values and username attributes are documented as unique ([user attributes][attr]); not found in docs |

- Sources, accessed 2026-12-23, `UNVERIFIED (docs only)`.
- With an email alias, a username cannot look like an email, and a user who later verifies an email
  that is already another user's alias takes it over with no error ([user attributes][attr]).
- With distinct usernames and no alias, do not rely on Cognito for email uniqueness.
- Letter case: a pool created through the API is case-sensitive unless
  `UsernameConfiguration.CaseSensitive` is `false` ([case sensitivity][case], docs only). The script
  does not set it, so the two "refused" rows hold for the same letter case only. Inference:
  `Jane@firm.com` and `jane@firm.com` would both be accepted, one in each tenant.

## Notes for E7 (open for the designer, not decided here)

Sources: [user attributes][attr], [UpdateUserPool][uup] and [case sensitivity][case], accessed
2026-12-23, `UNVERIFIED (docs only)`.

- An immutable attribute is written only when the user is created, and mutability cannot be changed
  later. So an immutable `custom:role` can never be changed for a user, while arch 8.2 says both
  attributes are immutable.
- By default an app client may write every attribute, and users can change their own mutable ones.
  Exclude `custom:tenant_id` and `custom:role` from `WriteAttributes` on every app client, and set
  `ReadAttributes` explicitly.
- The username and alias settings are fixed when the pool is created.
- Set `UsernameConfiguration` `CaseSensitive=false` when the pool is created: a case-sensitive pool
  cannot be changed to case-insensitive later, only replaced by a new pool ([case sensitivity][case]).

## Running it against a real account

`boto3` is not a backend dependency, so use a throwaway environment. From `backend/`, with AWS
credentials that allow these `cognito-idp` actions: `CreateUserPool`, `DeleteUserPool`,
`CreateUserPoolClient`, `AdminCreateUser`, `AdminSetUserPassword` and `AdminInitiateAuth`.

```bash
venv="$(mktemp -d)"  # private to you, unlike a fixed path under /tmp
python3 -m venv "$venv" && "$venv/bin/pip" install boto3==1.45.8
"$venv/bin/python" scripts/spikes/s_c2_cognito.py
```

The script creates one pool per sign-in setup in `us-east-1` (`AWS_DEFAULT_REGION` or the profile
region wins), signs one user in with `admin_initiate_auth` as a stand-in for the Authorization-code
flow, prints claim names and error codes, and deletes the pools it created. It does not try
`ForceAliasCreation` or an unverified email. Then replace the docs-only marks and the verdict basis
above with what it printed.

[id]: https://docs.aws.amazon.com/cognito/latest/developerguide/amazon-cognito-user-pools-using-the-id-token.html
[at]: https://docs.aws.amazon.com/cognito/latest/developerguide/amazon-cognito-user-pools-using-the-access-token.html
[ptg]: https://docs.aws.amazon.com/cognito/latest/developerguide/user-pool-lambda-pre-token-generation.html
[jwt]: https://docs.aws.amazon.com/cognito/latest/developerguide/amazon-cognito-user-pools-using-tokens-verifying-a-jwt.html
[attr]: https://docs.aws.amazon.com/cognito/latest/developerguide/user-pool-settings-attributes.html
[ts]: https://docs.aws.amazon.com/cognito/latest/developerguide/troubleshooting.html
[acu]: https://docs.aws.amazon.com/cognito-user-identity-pools/latest/APIReference/API_AdminCreateUser.html
[uup]: https://docs.aws.amazon.com/cognito-user-identity-pools/latest/APIReference/API_UpdateUserPool.html
[case]: https://docs.aws.amazon.com/cognito/latest/developerguide/user-pool-case-sensitivity.html
