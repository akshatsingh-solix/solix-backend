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

## Settings → Storage (owner only)

Usage against the plan, the largest collections, retention periods, recent clean-ups, **Clean up now**, and
**Delete all CRM data**. That button needs DELETE CRM DATA typed to confirm. It keeps the CRM rules, field matching,
reports and the Digiprise connection.

Code: `storage.py`, tests in `tests/test_storage.py`.
