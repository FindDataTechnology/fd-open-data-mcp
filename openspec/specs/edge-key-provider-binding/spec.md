# edge-key-provider-binding Specification

## Purpose
TBD - created by archiving change fix-edge-key-provider-binding. Update Purpose after archive.

## Requirements

### Requirement: Edge credentials are bound to one provider

A pairing token SHALL be issued for exactly one provider, and the connector
key minted from it SHALL carry that same provider binding. The observation
write path SHALL reject a request whose `provider` differs from the key's
binding with HTTP 403 `{"error": "provider_mismatch"}` and SHALL write nothing.
A key with no binding (a pre-binding legacy row) SHALL fail closed with HTTP
403 `{"error": "key_not_bound"}` rather than write for any provider.

#### Scenario: Key paired for A cannot write for B

- **WHEN** a runner presents a key paired for `edge-a` and posts observations
  with `provider: "edge-b"`
- **THEN** the response is 403 `provider_mismatch`
- **AND** no observation for `edge-b` is written

#### Scenario: Unbound legacy key fails closed

- **WHEN** a key row has `provider_name = NULL`
- **THEN** any observation delivery is rejected 403 `key_not_bound`
- **AND** nothing is written

#### Scenario: Bound key writes its own provider

- **WHEN** the same key posts `provider: "edge-a"`
- **THEN** the delivery is accepted and written

### Requirement: Operators can re-pair a legacy unbound key

Because a legacy key cannot be bound in place, the CLI SHALL expose
`re-pair-key --provider <name> [--email <label>]` which issues a one-time
pairing token bound to that provider and prints it (plus expiry). The README
SHALL document the redeploy/re-pair steps and a verification command. The
issued token SHALL redeem into a key carrying the named provider.

#### Scenario: CLI mints a bound token

- **WHEN** an operator runs `fd-open-data-mcp re-pair-key --provider edge-a`
- **THEN** the printed `fwp_` token redeems to a key whose `provider_name` is `edge-a`

