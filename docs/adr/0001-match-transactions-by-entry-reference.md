# Match transactions by entry_reference

persfin recognises transactions it has already copied to PocketSmith by an ID stored in the
PocketSmith memo.
We use Enable Banking's `entry_reference` for this, not `transaction_id`.
Enable Banking documents `transaction_id` as non-unique and liable to change between fetches,
while `entry_reference` is immutable across sessions for the same account.
Relying on `transaction_id` could therefore upload duplicates after a new consent.

## Consequences

- Syncing ignores `transaction_id` for matching, since a shared ID could hide a new transaction.
  An unconverted record stops the upload when its date and amount match.
- Memos written before this decision contain `transaction_id` and must be migrated
  while those IDs still match, before the consent that was active in December 2026 is replaced.
- A booked transaction is uploaded only when it has both IDs; otherwise it is reported as skipped.
  A missing `transaction_id` marks a record whose `entry_reference` may be positional
  (such as `2026-09-18-0`) and not yet stable.
