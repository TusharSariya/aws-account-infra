# AI Chat rehearsal backup

Run from a private workstation with the reviewed main checkout, Python 3.12+
with SQLite serialization, age, and the enrolled laptop SSH host key.
Use a private directory and a separate offline age identity. Keep a second
protected copy of that identity. Never upload decrypted records or keys to
Actions, issues or Git.

    python3 backup.py capture --identity "$KEY" "$DIRECTORY"
    python3 backup.py verify --identity "$KEY" "$SNAPSHOT"

The helper checks the main API address and original volume, reads the live
SQLite databases with the online backup API and packages uploads, database
relationships, configuration, authentication records and WEBUI_SECRET_KEY.
The encryption and restore checks run on the workstation. Only encrypted
bytes go to a temporary file, and the final link appears after successful
decryption and full comparison. Provider keys remain in llm-chat-secrets.
A changed database, stray upload, nonempty vector collection or failed
integrity check blocks the rehearsal.

This online snapshot is for rehearsal. For the final copy freeze writes,
confirm all gateway and application work is drained, keep the original pod
running through capture and verify the final encrypted backup independently.
Keep the original PVC and existing runtime Secret unchanged. Never replay
a rehearsal copy over newer writes.

## Offline migration rehearsal

Run `./rehearse.sh "$KEY" "$SNAPSHOT"` on a trusted Docker host with
amd64 support. The script shares loopback between two containers in an
isolated network namespace with no external interfaces or published ports.
The same Open WebUI digest as production runs Alembic against a disposable
PostgreSQL 17 database with pgvector. The private key stays on the host.
Database storage and the upload mirror use tmpfs. Container logs are disabled.
Use encrypted swap or a host with swapping disabled.

The importer checks the source table set and revision, rejects unsupported
populated tables and translates only the file paths. It compares every row
including credentials, session data, settings and JSON text after conversion.
Object checks use the full target keys and SHA-256. The rehearsal forces
corruption during verification, retries after transaction rollback and rejects
a second import into the populated database. It removes the database on exit.

This drill makes no external writes. The separate Roles Anywhere test covers
real object storage with synthetic bytes. Before final transfer require a new
drained capture, real S3 readback for every object, verified TLS to the
dedicated project, an empty destination and the unchanged signing Secret.
Keep the PVC through recovery acceptance. If any new writes have reached
PostgreSQL, freeze and reconcile those writes before considering PVC rollback.

The rehearsal now also boots two independent containers in sequence against
the restored PostgreSQL copy. Each uses the same activity adapter, restored
signing material, fresh in-memory caches, offline models and the pgvector
client. Neither can reach an external network. The test requires readiness,
an idle activity report, denial of anonymous conversation access, preserved
settings, authentication and association records and an empty initialized
vector table. Startup output stays on tmpfs. This does not test a live user
login, remote S3 access or a worker failover.
