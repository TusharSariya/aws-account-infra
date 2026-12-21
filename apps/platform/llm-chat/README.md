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
