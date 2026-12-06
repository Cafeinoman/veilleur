# Release notes

## Next version

### Changes

- **Collection warnings** (plugin API, additive): `Collected` gains `warnings`, stable codes that say why a collection is partial; `veilleur sources` shows them in a new column. A plugin that uses it needs Veilleur 0.2.0 or later. `SourceStatus` gains `warnings` too. The database is migrated (schema 3), after a backup.
- **Webhook**: the body names the pairing by its `key_id` in a `pairing` member and no longer carries its ntfy `topic`, which a third party could have used to read the pairing's notifications. A webhook receiver that read `topic` must read `pairing` instead.

## 0.1.0

First public version. It is an **alpha**: the protocol and the data formats may still change.

### Included

- **Collection**: `rss`, `json_api` and `page` collectors, plugins, shared collection, and an HTTP client with an SSRF guard.
- **Reports**: change detection, `delta`, `state` and `history` packages, `keywords`, `regex` and `dedup` filters, and `markdown` and `html` renderings in English and French.
- **Protocol 1.0**: signed and encrypted packages, signed requests, server key rotation, the `veilleur-protocol` library and test vectors checked by two implementations.
- **Delivery**: HTTPS or folder delivery, `ntfy` and `webhook` notifications that carry only counts, and the `veilleur-receive` reference receiver.
- **Administration**: the `veilleur` command line, pairing and revocation, and team subscriptions declared in TOML.
- **Deployment**: NixOS modules (host and isolated container), and systemd units with a Caddy configuration for other Linux distributions.

### Not verified

- Load with several hundred subscriptions.
- Issuing a real Let's Encrypt certificate.
- Building and running on `aarch64-linux`.

### Known limitations

- A member who is missing a purged package and has missed two or more key rotations must pair again.
- A running service does not follow a `key rotate` started by another process. Restart the service after a rotation.
- Unauthenticated requests are not rate limited.
- A broken team declaration (a missing plugin, for example) stops the round before any collection.
- The port conflict check only covers what NixOS can see during evaluation.

Pairing secrets offer no forward secrecy: see the [threat model](threat-model.md).
