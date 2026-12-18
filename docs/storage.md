# Database storage

MongoDB Atlas stops every write once a plan's storage is used up. Then forms, imports and even a server start fail.
MarkHub keeps usage under a **target** share of the plan (55%) and never lets large writes pass a **ceiling** (60%).

Usage is data size plus index size, the measure Atlas uses for shared plans. The plan size defaults to
`STORAGE_LIMIT_MB` (512, the free plan). The owner can change it with the target and ceiling in Settings → Storage.

## What is cleared, and when

Every hour (ops loop) and at start-up, each rule below deletes records older than its normal period. If usage is
still above the target, periods shorten in four steps toward their floor, top of the list first, until usage is
back under the target.

| Data | Normal | Floor |
|---|---|---|
| Web lookups cache | 30 days | 1 |
| SEO data cache | 30 days | 1 |
| Visitor network cache | 90 days | 7 |
| Digiprise webhook receipts | 30 days | 3 |
| Digiprise connection log | 90 days | 14 |
| Sign-in attempts | 30 days | 1 |
| Background job history (finished jobs) | 45 days | 7 |
| Email and LinkedIn webhook receipts | 60 days | 7 |
| Alert history | 120 days | 30 |
| Vendor usage records | 400 days | 60 |
| Website page events (raw) | 180 days | 45 |
| Anonymous visitor profiles (never a lead) | 395 days | 90 |
| AI tool audit log | 365 days | 90 |
| AI model call log | 400 days | 120 |

Never cleared here: leads, Radar accounts and signals, outbound contacts, sends and replies, CRM records,
content, files, settings, compliance records.

If usage is still over the ceiling after clean-up, the watchdog alerts.

## Large writes

* **Before a CRM import:** the space it needs is estimated (company 0.8 KB, contact 1.0 KB, deal 3.5 KB a record,
  indexes included). The import is refused, with the numbers, if it would pass the ceiling.
* **During an import:** it pauses at the ceiling. Resume continues it once there is room.
* **If Atlas is full anyway:** the server still starts (each start-up step is skipped on a database error), so
  the site stays up. Imports stop with a plain message.

## CRM records are lean

Only the fields MarkHub uses are stored. Blank fields and unused export columns stay in Digiprise:
descriptions, phones, addresses, website, time zone, unmatched columns. On the December 2026 exports (88k companies,
102k contacts, 2.8k deals) the CRM takes 167 MB with indexes, against 374 MB before.

## Uploaded files live outside the database

Uploaded files (PDFs, images, documents, and the ones copied from solix.com) took 312 MB of the 512 MB plan. Files
belong in file storage built for them, so MarkHub keeps them in an S3-compatible bucket and keeps only a small record
of each file in MongoDB.

* **Which storage:** Backblaze B2 (free up to 10 GB, no card needed), Supabase Storage (free up to 1 GB, no card), Cloudflare R2
  or Amazon S3. Any S3-compatible service works.
* **Connect it:** Settings → Database storage → File storage. Enter the endpoint, bucket, access key and secret, then
  **Test**. The secret is stored encrypted (with `MARKHUB_SECRET_KEY`, see GO-LIVE) and never shown again. Or set `FILES_S3_ENDPOINT`, `FILES_S3_BUCKET`,
  `FILES_S3_REGION`, `FILES_S3_ACCESS_KEY` and `FILES_S3_SECRET` on the server.
* **Moving existing files:** once connected, the server moves 25 files a minute. Each copy is uploaded, its size is
  checked in the bucket, and only then is the database copy removed. A file whose checksum doesn't match its record
  stays where it is. Stopping and restarting is safe. **Move now** moves the next batch at once.
* **New uploads** go straight to the bucket. If the bucket can't be reached, the file is kept in the database instead,
  so an upload never fails because of it.
* **Links don't change.** `/api/files/{id}/{name}` checks access exactly as before (images public, documents only
  when live and not gated, or with a signed link), then sends the browser to a signed bucket link that lasts an hour.
* **Email attachments** are read from wherever the file is.
* Keep the bucket **private**. MarkHub signs every link.

**When Atlas is already blocking writes.** Moving a file normally ends with an update that removes its database copy,
and a full Atlas plan refuses updates. So when that happens MarkHub moves all files at once, each step checked before
the next: every file is copied to the bucket and its size checked; the list of file records is saved in the bucket
(`markhub/records/files-manifest.json`) and read back; then the files collection is dropped, which Atlas still allows
and which frees the space. The records are put back from the list every minute until Atlas allows writes again, and
the list is removed only when all are back. Meanwhile files are served from the list, and a restart reloads it. If any
file can't be checked, nothing is removed.

**Every database counts.** Atlas measures the whole cluster against the plan. Settings → Database storage shows other
databases on the cluster (old copies, test databases) with their size; the owner can delete one by typing its name.
MarkHub's own database can't be deleted there.

**Backblaze B2, step by step (free, no card):**

1. Sign up at backblaze.com → B2 Cloud Storage (email and password only).
2. Buckets → **Create a Bucket**: a unique name (for example `solix-markhub-files`), Files in Bucket **Private**,
   Default Encryption on. Copy the bucket's **Endpoint** (for example `s3.us-west-004.backblazeb2.com`).
3. Application Keys → **Add a New Application Key**: allow access to that bucket only, type **Read and Write**.
   Copy the **keyID** and the **applicationKey**. The applicationKey is shown once.
4. MarkHub → Settings → Database storage → File storage: Endpoint `https://` + the endpoint, the bucket name, Access
   key ID = keyID, Secret = applicationKey. Leave Region blank (read from the endpoint). Save, then Test.

Free use covers 10 GB stored and downloads up to three times that each month, far more than MarkHub's files need.

**Supabase Storage (free, no card, 1 GB):** create a project → Storage → New bucket (private) → Storage settings →
S3 connection: copy the endpoint (`https://<project>.supabase.co/storage/v1/s3`) and region, and create an access key.

Cloudflare R2, step by step: Cloudflare dashboard → R2 → Create bucket (for example `markhub-files`) → Manage R2 API
tokens → Create API token with *Object Read & Write* on that bucket. Copy the Access Key ID, the Secret Access Key and
the S3 endpoint (`https://<account id>.r2.cloudflarestorage.com`). Region: `auto`.

Code: `filestore.py`, tests in `tests/test_filestore.py`.

## Settings → Storage (owner only)

Usage against the plan, the largest collections, retention periods, recent clean-ups, **Clean up now**, and
**Delete all CRM data**. That button needs DELETE CRM DATA typed to confirm. It keeps the CRM rules, field matching,
reports and the Digiprise connection.

Code: `storage.py`, tests in `tests/test_storage.py`.
