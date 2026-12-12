# 049: audit checkpoints, signatures and anchoring

Sandcastle calls its audit trail "tamper-evident". Until this change that held
only against people who cannot write the database. This note states the threat
model, what was added, what each configuration detects, and what it does not.

## The gap

`audit_events` is a SHA-256 hash chain per run (and one global chain for
events without a run). Each entry hashes its content plus the previous entry's
hash. The hash is unkeyed and the chain is stored in the same database it
protects. So anyone who can write that database can:

- **T1** change or remove events of a run and recompute every hash after the
  change;
- **T2** delete a run and its whole chain;
- **T3** cut off the tail of a chain.

`verify_audit_chain` reports all three as intact.
`tests/test_audit_threat_model.py` performs each attack against the chain and
keeps that result as a regression test of the threat model.

## Attackers

| | Can write the DB | Holds the signing key | Can rewrite every anchor |
|---|---|---|---|
| **A0** outsider, read-only DB user, bad restore | no | no | no |
| **A1** DB-write insider (DBA, leaked DB credentials, SQL injection) | yes | no | no |
| **A2** A1 who also has the signing key (e.g. reads the server's env) | yes | yes | no |
| **A3** controls the application server, the key and every anchor sink | yes | yes | yes |

Nothing here defends against **A3**. Such an attacker can make the server
write whatever history they want, sign it, and send it to every sink. Only
anchors the attacker cannot reach (a receipt a client stored, a SIEM run by
another team, WORM storage) bound what A3 can rewrite after the fact. A3 can
also change events before they are sealed.

## What was added

### Checkpoints (`audit_checkpoints`, migration `025`)

A checkpoint seals a chain at a point in time. Its signed body is:

```
{v, seq, scope, run_id, tenant_id, reason, event_count, head_hash, sealed_at,
 prev_checkpoint_hash}
```

`checkpoint_hash = sha256(canonical JSON of the body)`. `seq` and
`prev_checkpoint_hash` link **every** checkpoint of the instance into one
sequence, whatever run it belongs to. Removing a checkpoint, or a run together
with its checkpoint, leaves a gap or a broken link. `run_id` is a plain string
without a foreign key, so deleting a run does not cascade into its evidence.

**When a chain is sealed.** After the audit events `run.completed`,
`run.failed`, `run.cancelled`, `run.budget_exceeded` and `step.accept` (`SEAL_EVENTS` in
`engine/audit_anchor.py`, hooked in `executor._emit_audit_event` and the cancel
route). `step.accept` is included because its evidence pack is the record most
worth proving, and a run can wait a long time for approval after writing it.
Sealing again with no new events is a no-op. `sandcastle audit seal [--run ID]`
seals on demand, including the global chain, which is never sealed
automatically. A run stopped by its budget writes `run.budget_exceeded` and is
sealed like any other terminal state; a cancelled run is sealed by the cancel
route and again when the executor observes the cancel, so events written in
between are covered.

Sealing is one DB transaction (read the chain's hashes, write one row) under a
lock on the sequence: a PostgreSQL advisory lock, or an in-process lock on
SQLite. A cross-process race on SQLite hits the unique `seq` and retries.
Checkpoints are **on by default** (`audit_checkpoints_enabled`). They cost one
small write per run, and they give every run response the receipt below.

### Signatures (Ed25519)

When `SANDCASTLE_AUDIT_SIGNING_KEY` (PEM PKCS#8, or the 32-byte seed as
hex/base64) or `AUDIT_SIGNING_KEY_FILE` is set, every checkpoint is signed over
its canonical body. The key is read from the environment or a file, never from
the database. The database settings restore (`db_settings.py`) cannot override
any audit setting. `key_id` is the first 16 hex characters of SHA-256 over the
raw public key.

- `sandcastle audit keygen` prints a new private key.
- `sandcastle audit pubkey` prints the public key to hand to auditors.

Signing needs the optional `security` extra (`cryptography`). Without it, or
without a key, checkpoints are still written, unsigned. The receipt says
`"signed": false` and every verify report says why. Neither
`engine/signing.py` nor `engine/audit_anchor.py` imports `cryptography` at
module load.

### Anchors outside the database

All anchor sinks are off by default. `AUDIT_ANCHOR_SINKS` takes a
comma-separated list.

- **`file`** appends one JSON line per checkpoint (body, `checkpoint_hash`,
  signature) to `AUDIT_ANCHOR_FILE_PATH`, using `O_APPEND` and `fsync`. Put the
  file on another volume, ship it with a log forwarder, or use WORM storage. A
  file on the same disk that A1 can also write adds little.
- **`webhook`** POSTs `{"event": "audit.checkpoint", "checkpoint": {...}}` to
  `AUDIT_ANCHOR_WEBHOOK_URL`, for example a SIEM. It goes through the same
  outbound protections as run webhooks:
  - the hostname is resolved at delivery time and every address must be public
    (`dispatcher._resolve_and_check_ip`);
  - the connection is pinned to the validated address;
  - redirects are never followed;
  - the body is HMAC-signed with `WEBHOOK_SECRET` when one is set.

  5xx and network errors are retried twice. 4xx is not retried.
- **The caller is an anchor.** `GET /api/runs/{id}`, the sync run response and
  the completion webhook payload carry `audit_checkpoint`: the receipt (body,
  `checkpoint_hash`, signature, `signed`, `anchor_status`). A client that
  stores receipts holds a copy the database cannot rewrite. This is the
  cheapest anchor and works air-gapped.
- **`rfc3161` is not implemented.** A correct client must DER-encode the
  request, then parse the CMS `SignedData` response. It must also check the
  `TSTInfo` message imprint and nonce, verify the TSA signature over the signed
  attributes, and validate the TSA certificate chain. The current dependencies
  have no ASN.1/CMS library, and `cryptography` has no CMS verification.
  Hand-written CMS verification is exactly the "half right" this work was told
  not to ship. Configuring `rfc3161` is therefore reported as a failed anchor
  (`anchor sink 'rfc3161' is not implemented`). It is never silently skipped.
  Adding it properly means taking a dependency such as `rfc3161-client`. The
  practical consequence: `sealed_at` is the server's clock, not a trusted time.

Anchoring happens at seal time, never per event. It runs in a background task.
The file write goes to a thread, and the webhook uses async httpx. It never
blocks the event loop and never fails the run. `sandcastle run --local` waits
for pending anchors before it exits.

**Failure policy.** `AUDIT_ANCHOR_FAILURE_POLICY` takes one of two values:

- **`mark`** (the default) sets the checkpoint's `anchor_status` to
  `unanchored`, logs an error, and shows the status in run responses and
  receipts.
- **`log`** only logs a warning. The status stays `pending`, so it never claims
  to be anchored.

Unknown values behave as `mark`. The default is fail-closed because a missing
anchor that nobody notices reads as protection that is not there. Marking costs
a status field, not an outage. Verification never trusts `anchor_status`
anyway: it checks the anchor itself.

## Verification

`verify_run_audit` checks the following:

- the chain recomputes;
- every checkpoint of the run recomputes its hash;
- each checkpoint's `event_count` does not exceed the events present (T3);
- the event at position `event_count - 1` still has `head_hash` (T1);
- the signature, if a public key is available. The verifier uses the
  `--public-key` given, else the configured key;
- the checkpoint links to its neighbours in the instance sequence.

Then it checks every external record for the run (anchor file lines, client
receipts) the same way, and compares each against the database checkpoint with
the same `seq`. `verify_checkpoint_sequence` checks the following:

- seq is contiguous from 1;
- each checkpoint links to the previous one, and its hash recomputes;
- signatures, when a public key is available;
- every anchored checkpoint is still in the database, identical. An anchored
  `seq` beyond the database's last one is how removing the newest checkpoints
  shows up.

Reports end in one of three states:

- `intact_anchored`: everything checks and at least one external record for the
  scope matched. Events after the last anchored checkpoint are listed as not
  covered.
- `intact_unanchored`: consistent as far as the database can tell. The report
  says plainly that this only protects against parties without database write
  access, unless checkpoints are signed with a key they do not hold.
- `mismatch`: lists each problem with its kind and location. Kinds include
  `chain_broken`, `head_mismatch`, `events_missing`, `checkpoint_mismatch`,
  `checkpoint_missing`, `signature_invalid`, `signature_missing`,
  `sequence_gap` and `sequence_link_broken`. The location is a checkpoint
  `seq`, an event index, or a source (database, anchor, receipt).

The verifier is exposed in three places:

- **CLI.** `sandcastle audit verify <run-id> [--db] [--anchor-file F]
  [--receipt R ...] [--public-key K] [--json]`. When no cassette exists for a
  run id it goes to the database path. It defaults to the configured file sink.
  Exit codes: `0` intact and anchored, `2` intact but unanchored, `1` mismatch.
  `sandcastle audit checkpoints` verifies the sequence. Cassette verification
  is unchanged.
- **API (admin).** `GET /api/audit/verify/{run_id}` returns the old fields
  plus `status` and `report`. `valid` becomes false on a mismatch. `POST` to
  the same path takes `{"receipts": [...]}`. `GET /api/audit/checkpoints/verify`
  verifies the sequence. The API reads the configured file sink. A verifier
  that distrusts the server should run the CLI against a database copy and its
  own anchor copy.

## What each configuration detects

✅ detected, ❌ not detected. "Receipt" means a client compared against a
receipt it stored.

**Default: unsigned checkpoints, no sinks.**

| Attacker | T1 rewrite | T2 delete run | T3 truncate |
|---|---|---|---|
| A0 | ✅ | ✅ (sequence gap) | ✅ |
| A1 | ❌, receipt ✅ | ❌ (re-links the sequence), receipt ✅ | ❌, receipt ✅ |

**Signing key set, no sinks.**

| Attacker | T1 rewrite | T2 delete run | T3 truncate |
|---|---|---|---|
| A1 | ✅, except when the run's checkpoint is the newest and is deleted with it | ✅, except removing the newest checkpoint(s) | ✅, with the same exception as T1 |
| A2 | ❌, receipt ✅ | ❌, receipt ✅ | ❌, receipt ✅ |

**File or webhook anchor, unsigned.**

| Attacker | T1 rewrite | T2 delete run | T3 truncate |
|---|---|---|---|
| A1 who cannot touch the anchor | ✅ | ✅ | ✅ |

**Signing plus an anchor.**

| Attacker | T1 rewrite | T2 delete run | T3 truncate |
|---|---|---|---|
| A1 | ✅ | ✅ | ✅ |
| A2 | ✅ | ✅ | ✅ |

**Any configuration.** A3 is not detected in any column. Only a receipt, or an
anchor A3 cannot reach, detects A3.

Every ✅ applies to **sealed** events only. An event appended after a run's last
checkpoint, for example `dlq.resolved` after completion, is reported as
unsealed and is not protected until the next seal. Signatures alone do not stop
an A1 from deleting the newest checkpoint(s): nothing after them links to them.
That needs an anchor or a receipt.

`tests/test_audit_anchoring.py` covers the A1 rows. It also asserts the A1 ❌
cells as documented limits: an unsigned forgery with no anchor, a re-linked
sequence with no anchor, and removal of the newest checkpoint. The A2 and A3
rows follow from key possession and are argued here, not tested.

## Known limitations and interactions

- **Key rotation.** Verification takes one public key. Checkpoints signed by
  an earlier key report `signature_invalid` under the new one. Keep old public
  keys and verify older ranges with them. Multi-key verification is not built.
- **Deleting a run** through `DELETE /api/runs/{id}` keeps its audit events.
  The foreign key sets `run_id` to NULL, which moves them into the global
  chain; that predates this change. The run's checkpoint stays, so verifying
  the deleted run reports `events_missing`. That is true, and it is how a
  deletion should look.
- **Large anchor files** are read whole for each verification. That is fine for
  millions of lines, but not designed for more.
- **The global chain** (events without a run) is sealed only by
  `sandcastle audit seal`.
- **Cassettes** in `black_box` mode remain HMAC-signed with the shared
  `audit_key`. Whoever holds that key, which includes the server, can re-sign a
  cassette. Insider-proof evidence comes from the checkpoints above, not from
  the cassette signature.
