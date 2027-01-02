# Open WebUI object storage

Use the protected AWS plan and apply. The Chat role can enumerate this one
bucket and manipulate current objects under uploads/. Keep S3_KEY_PREFIX
set to uploads, disable tagging, and leave static access keys unset.
Only mount the leaf and key in Open WebUI. Configure the SDK credential
process with the pinned aws_signing_helper, certificate and key paths and
the three ARNs from the storage output. The SDK must refresh before the
one-hour session expires. Require upload, download, denied sibling prefix,
denied permanent version removal and a second read after expiry before use.

## Renewal and recovery

Keep the issuing key offline, outside Git, state and the cluster. Check the
leaf with `openssl x509 -checkend 1209600 -noout -in tls.crt` daily and
before releases. Rotate with at least 14 days remaining. Generate a fresh
P-256 key and CSR with CN homelab-llm-chat-webui. Sign for 90 days with
digitalSignature, clientAuth and CA:FALSE. Verify against ca.pem and
replace the workload secret atomically. Prove issuance before retiring
the previous credential. If compromised, disable the profile and anchor
through protected apply, account for existing sessions and rotate the
trust anchor before re-enabling.

For accidental deletion, freeze writes. Use the recovery administrator to
list versions for the exact key and copy the verified previous version to
a new current version. Compare SHA-256 against the encrypted backup
manifest, then check the application association before releasing the
freeze. Noncurrent versions expire after 30 days. Never empty the bucket
to resolve a failed deletion plan.

## Expiration alarm

The hosted chat-certificate workflow checks the registered public leaf and
issuing CA daily at 13:19 UTC. A failed run is an operator alert, including
when credentials are missing, invalid or within 14 days of expiration. Keep
GitHub Actions failure notifications enabled. The check never contacts the
gateway. On each rotation register the identical public leaf with
`gh secret set LLM_CHAT_RA_CERT --env prod < tls.crt`, run
`gh workflow run chat-certificate.yml --ref main` and verify the workload
secret contains that certificate before accepting the rollout. Never upload
the CA private key. Use the leaf private key only in the WebUI volume.
