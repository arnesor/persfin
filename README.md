# PersFin

[![Tests](https://github.com/arnesor/persfin/actions/workflows/tests.yml/badge.svg)][tests]
[![Coverage](https://sonarcloud.io/api/project_badges/measure?project=arnesor_persfin&metric=coverage)][sonarcov]
[![Quality Gate Status](https://sonarcloud.io/api/project_badges/measure?project=arnesor_persfin&metric=alert_status)][sonarquality]

[![pre-commit](https://img.shields.io/badge/pre--commit-enabled-brightgreen?logo=pre-commit&logoColor=white)][pre-commit]
[![Ruff](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/ruff/main/assets/badge/v2.json)](https://github.com/astral-sh/ruff)
[![uv](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/uv/main/assets/badge/v0.json)](https://github.com/astral-sh/uv)

[tests]: https://github.com/arnesor/persfin/actions?workflow=Tests
[sonarcov]: https://sonarcloud.io/summary/overall?id=arnesor_persfin
[sonarquality]: https://sonarcloud.io/summary/overall?id=arnesor_persfin
[pre-commit]: https://github.com/pre-commit/pre-commit

Personal finance code that fetches European bank transactions via [Enable Banking].

It also includes a [Firefly III] Docker setup and integration
for importing transactions into Firefly III, using Enable Banking.

## Requirements

- Python 3.13+
- [uv] package manager.
- A sandbox or production app registered at [Enable Banking].
- The private key `.pem` file downloaded when registering the Enable Banking app,
  placed in the project root.
- A self-signed certificate for https.

## Configure Enable Banking

1. Register a user at [Enable Banking].
2. Click on your profile name and select API applications.

### Sandbox app

- Add a new sandbox application.
  - Select Generate a private RSA key in the browser.
  - Enter an application name.
  - Allowed redirect URLs:
    - <http://localhost:8000/callback>
    - <https://localhost:8000/callback>
    - <https://importer.localhost/eb-callback>
  - Download the `.pem` file and store it in the root directory of the repo.
  - The application ID is the first part of the `.pem` file name.

### Production app

1. Add a new production application.
   - Select Generate a private RSA key in the browser.
   - Enter an application name.
   - Allowed redirect URLs:
      - <https://localhost:8000/callback>
      - <https://importer.localhost/eb-callback>
   - Application description: App for getting personal transactions
   - Email for data protection matters: Your email address
   - Privacy URL: <https://arnesor.github.io/persfin/privacy>
   - Terms URL: <https://arnesor.github.io/persfin/terms>
   - Download the `.pem` file and store it in the root directory of the repo.
   - The application ID is the first part of the `.pem` file name.
2. Link accounts
   - For each bank account you want to access:
      - Click on the Link accounts button.
      - Select country and bank name.
        Set usage type to Personal.
      - Click on the Link button.

## Setup a self signed certificate for https

1. Install [mkcert](https://github.com/FiloSottile/mkcert):

| Platform | Command                              |
|---|---------------------------------------------|
| Windows | `winget install FiloSottile.mkcert`   |
| Linux | `sudo apt install mkcert libnss3-tools` |
| macOS | `brew install mkcert`                   |

And then:

```shell
mkcert -install
```

2. Create a self-signed certificate:

Run this from the `firefly/certs/` directory:

```shell
mkcert localhost importer.localhost firefly.localhost
```

This produces `localhost+2.pem` (certificate) and `localhost+2-key.pem` (private key).

## Quick start – interactive CLI

The easiest way to use persfin is the interactive CLI.
On first use it lets you select Norwegian banks and accounts, opens each bank login in your browser,
and stores those selections for later runs.
It prints balances and recent transactions and writes the transactions to CSV files.

### Configure

1. Copy `.env.example` in the root directory to `.env`.
2. Open the `.env` file, and set the Enable Banking application ID
   and `.pem`-file to the one you downloaded from Enable Banking.

### WSL config

If you are using the program in linux in WSL2 on Windows,
you need to make it to open authentication in your normal Windows browser.
Do that this way:

Install `wslview` inside WSL:

```bash
sudo apt update
sudo apt install wslu
```

To make this permanent, add this to `~/.bashrc`:

```bash
export BROWSER=wslview
```

Then reload it:

```bash
source ~/.bashrc
```

### Run

```bash
uv run persfin-cli
```

### PocketSmith synchronization

The CLI can optionally send booked transactions from selected bank accounts to PocketSmith
transaction accounts.
Pending transactions are not uploaded, and ordinary CLI runs remain CSV-only.

1. Create a developer key in PocketSmith under **Settings > Security**.
2. Set the developer key shown in `.env.example`.
   On the first PocketSmith run,
   the CLI asks for a destination for each selected account with an IBAN.
   You can select a PocketSmith account or persistently skip that source account.
   These decisions are stored by source IBAN and PocketSmith account ID.
   Each PocketSmith destination can be mapped from only one source IBAN
   so duplicate transaction detection remains unambiguous.
3. Optionally choose a permanent cutover date after transactions previously imported from CSV;
   older transactions will never be uploaded by this integration.
   Without one, sync uses `--from-date` or the last 90 days.
4. Run:

```bash
uv run persfin-cli --pocketsmith
```

You can restrict a run further with `--from-date YYYY-MM-DD`.
When a cutover is configured, the later of that date and `POCKETSMITH_CUTOVER_DATE` is used.
Uploaded transactions retain a stable Enable Banking identity in PocketSmith's memo field,
so retries skip transactions already created, including after a partially failed run.

Example:

```bash
uv run persfin-cli -fd 2026-09-04 --pocketsmith --debug
```

Transactions are matched by Enable Banking's `entry_reference`,
which stays the same after a new bank login.
Older persfin versions stored `transaction_id`, which may change.
Convert those memos once, while the bank session they were created with is still active:

```bash
uv run persfin-cli migrate-memos -fd 2026-10-01          # dry run
uv run persfin-cli migrate-memos -fd 2026-10-01 --apply
```

Memos are changed only when the match is certain.
Others are listed for review, with a memo to paste in PocketSmith if it is the same transaction.
Applying first saves the previous memos to `~/.persfin/memo_backup_*.csv`.

The merchant shown in PocketSmith is the counterparty's name followed by any message,
or the shop for card purchases.
Reference and account numbers, card number, purchase date and foreign amount go in the note.
To improve transactions uploaded by older versions
(merchants you renamed and notes you wrote are kept):

```bash
uv run persfin-cli update-merchants -fd 2026-10-01            # dry run
uv run persfin-cli update-merchants -fd 2026-10-01 --apply
```

### Stored CLI configuration

Bank, account, and PocketSmith selections are stored in `~/.persfin/config_<APP_ID>.json`.
Enable Banking authorization sessions remain separate in `~/.persfin/session_cache_<APP_ID>.json`.

```bash
uv run persfin-cli config list
uv run persfin-cli config list enablebanking
uv run persfin-cli config list pocketsmith
uv run persfin-cli config list sessions

uv run persfin-cli config clear enablebanking
uv run persfin-cli config clear pocketsmith
uv run persfin-cli config clear sessions
uv run persfin-cli config clear all
```

Clearing `enablebanking` retains valid authentication sessions
so selected banks can be configured again without an unnecessary login.
Clearing `sessions` retains bank and account selections
but forces each configured bank to be authenticated on the next run.
Clearing `all` removes both selections and sessions.
Configuration and cache files use owner-only permissions on POSIX systems.

### Daily sync on a Raspberry Pi

`persfin-cli sync` uploads to PocketSmith without prompts, a browser, or CSV files.
It covers the last 14 days, and further back after missed days.
The timer runs it at 07:00 and again at 13:00, which does nothing if the first run worked.

Push alerts are sent when:

- the bank login ends in 14, 3 and 1 days, or has ended,
- a sync fails and a retry did not help,
- booked transactions could not be uploaded (only the count is sent),
- the upload was stopped because it would probably create duplicates.

You need a 64-bit Raspberry Pi OS
(`dpkg --print-architecture` prints `arm64`),
SSH access with a key, the [ntfy](https://ntfy.sh) app,
and optionally a [Healthchecks.io](https://healthchecks.io) check with a period of 1 day and a grace time of 8 hours.

1. On the Pi, install persfin.
   This creates a `persfin` user that accepts the same SSH keys as yours:

   ```bash
   sudo apt install -y git
   git clone https://github.com/arnesor/persfin.git
   sudo persfin/deploy/install.sh
   ```

2. On the PC, copy the settings, key and selections, then the bank session.
   Set `SYNC_HOST=persfin@<pi address>` in the PC's `.env` first:

   ```bash
   scp .env <app id>.pem persfin@<pi address>:persfin/
   scp ~/.persfin/config_<app id>.json persfin@<pi address>:.persfin/
   uv run persfin-cli login --push-only
   ```

3. On the Pi, as `persfin` (`ssh persfin@<pi address>`), protect the files, set `NTFY_URL`,
   `HEALTHCHECK_URL` and `POCKETSMITH_CUTOVER_DATE` in `~/persfin/.env`, and do a dry run:

   ```bash
   chmod 600 ~/persfin/.env ~/persfin/*.pem ~/.persfin/*.json
   cd ~/persfin && .venv/bin/persfin-cli sync --dry-run
   ```

4. When the counts look right, start the timer from your own user on the Pi:

   ```bash
   sudo systemctl enable --now persfin-sync.timer
   ```

Everyday commands:

```bash
uv run persfin-cli login                 # on the PC: renew the bank login
uv run persfin-cli login --push-only     # on the PC: copy the session again
.venv/bin/persfin-cli log --days 7       # on the Pi: read the detailed log
.venv/bin/persfin-cli sync --force       # on the Pi: sync again today
deploy/update.sh                         # on the Pi: review and install updates
```

Only one run at a time can write to PocketSmith on each machine.
This cannot stop the PC and the Pi from overlapping,
so do not use `--pocketsmith` on the PC around 07:00 and 13:00 once the timer is running.

A `sync --from-date` that starts later than the automatic period does not count as the daily sync,
so the next run still covers the days in between.

Logs contain transaction details, are readable only by the `persfin` user,
and are deleted after 90 days.

### Debug transaction exports

Use `--debug` to write complete API transaction records in addition to the normal reduced CSV
exports:

```bash
uv run persfin-cli --debug
uv run persfin-cli --pocketsmith --debug
```

Enable Banking records are written once per source account as `data/<account>_debug.csv`.
With PocketSmith synchronization enabled,
every PocketSmith transaction read
for duplicate detection is written to `data/pocketsmith_<transaction-account-id>_debug.csv`.
Nested arrays and objects are stored as JSON within their CSV cells;
scalar values are JSON-encoded too so empty, null, and missing values remain distinguishable.
These files contain sensitive raw financial data and should not be shared.

Sample session:

```text
Fetching available banks for country 'NO'…

Found 23 bank(s):

    1.  BRAbank
    2.  DNB Bank
    3.  Eika Alliansen
    …
   23.  Sbanken

Select a bank [1–23]: 23

→ You selected: Sbanken (NO)

Opening browser for bank login…
  https://auth.enablebanking.com/…

Waiting for you to complete the bank login in your browser…

✅ Login successful!

════════════════════════════════════════════════════════════
  Session ID : xxxxxxxx-…
  Accounts   : 2
════════════════════════════════════════════════════════════

── Account: <uid1> ──
   closingBooked                    12345.67 NOK
   …
```

## Running the REST API server

```bash
uv run uvicorn persfin.main:app --reload
# or
uv run persfin
```

The server starts at **<http://localhost:8000>**.
Interactive API docs are available at **<http://localhost:8000/docs>**.

## REST API usage flow

### 1. List available Norwegian banks

```bash
curl http://localhost:8000/banks?country=NO
```

### 2. Start the bank authorisation

```bash
curl -s -X POST http://localhost:8000/connect \
  -H "Content-Type: application/json" \
  -d '{"aspsp_name": "Sbanken", "aspsp_country": "NO"}' | python -m json.tool
```

The response contains a `url` – open it in your browser.
The bank sandbox login credentials are typically `customera / 12345678`.

### 3. Callback (automatic)

After you log in, the bank redirects to `http://localhost:8000/callback?code=…`.
The app exchanges the code for a session automatically and shows the connected accounts.

### 4. Fetch accounts

```bash
curl http://localhost:8000/accounts
```

### 5. Fetch balances

```bash
curl http://localhost:8000/accounts/<account_uid>/balances
```

### 6. Fetch transactions

```bash
# Last 90 days (default)
curl https://localhost:8000/accounts/<account_uid>/transactions

# From a specific date
curl "https://localhost:8000/accounts/<account_uid>/transactions?date_from=2024-01-01"

# Next page (pagination)
curl "https://localhost:8000/accounts/<account_uid>/transactions?continuation_key=<key>"
```

## Project structure

```text
src/persfin/
├── main.py                  # slim: app + exception handler + router includes
├── schemas.py               # all Pydantic models in one file
├── core/
│   ├── config.py            # pydantic-settings (was persfin/config.py)
│   └── session_store.py     # SessionStore + get_store + StoreDep (was in main.py)
├── services/
│   ├── enablebanking.py     # Enable Banking HTTP client
│   └── pocketsmith.py       # PocketSmith HTTP client and synchronization
└── api/
    ├── banks.py             # GET /banks
    ├── auth.py              # POST /connect, GET /callback
    └── accounts.py          # GET /accounts + balances + transactions

```

## Development

Please see the [Contributor Guide] for details on running development tasks.

## Firefly III integration

Requirement: A working docker installation.

### Configuration

Go to the `firefly` directory and copy all `.example` files to the same filename,
without the `.example` extension.

Edit the following variables in the files:

`.db.env`: Change the MYSQL_PASSWORD to your own password.

`.env`: Change the DB_PASSWORD to the same as the MYSQL_PASSWORD.

`.importer.env`: Set FIREFLY_III_ACCESS_TOKEN to the personal access token generated by following
[this description](https://docs.firefly-iii.org/how-to/firefly-iii/features/api/).

Start the containers, in the firefly directory:

```shell
docker compose -f docker-compose.yml up -d --pull=always
```

Open the Firefly III web interface at <https://firefly.localhost/>

Open the Data Importer web interface at <https://importer.localhost/>

Showing logs:

```shell
docker compose -f docker-compose.yml logs -f
````

Shutting down the containers:

```shell
docker compose -f docker-compose.yml down
```

## Contributing

Contributions are very welcome.
To learn more, see the [Contributor Guide].

## License

Distributed under the terms of the [MIT license][license],
_PersFin_ is free and open source software.

## Issues

If you encounter any problems, please [file an issue] along with a detailed description.

## Credits

This project was generated with the [Python uv project template].

[python uv project template]: https://github.com/arnesor/uv-template
[file an issue]: https://github.com/arnesor/persfin/issues
<!-- github-only -->

[license]: https://github.com/arnesor/persfin/blob/main/LICENSE
[contributor guide]: https://github.com/arnesor/persfin/blob/main/CONTRIBUTING.md

[Enable Banking]: https://www.enablebanking.com
[Firefly III]: https://www.firefly-iii.org/
[uv]: https://docs.astral.sh/uv/
