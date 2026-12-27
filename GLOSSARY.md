# persfin

persfin copies personal bank transactions from European banks into personal finance tools.

## Language

**Consent**:
The permission a person gives their bank, with BankID, for persfin to read their accounts until a fixed end date.
_Avoid_: Authentication, login

**Session**:
The access persfin holds as the result of one consent. It ends when the consent expires or is revoked.
_Avoid_: Authentication, token

**Sync**:
One unattended run that copies booked transactions to PocketSmith.
_Avoid_: Import, export, upload job
