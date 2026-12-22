# Running VeriKYB in detail

The [README](../README.md#run-it) starts VeriKYB with the demo. This page has the rest.

## pgvector on Windows

Hosted Postgres (Supabase, Azure, Neon) usually has pgvector, and on Linux and macOS it is a package
(`postgresql-16-pgvector`, `brew install pgvector`). On Windows, build it once:

1. Install Visual Studio Build Tools with the "Desktop development with C++" workload.
2. Clone [pgvector](https://github.com/pgvector/pgvector) and open an "x64 Native Tools Command
   Prompt" in it, as administrator.
3. Run `set "PGROOT=C:\Program Files\PostgreSQL\18"`, with your version's folder, then
   `nmake /F Makefile.win` and `nmake /F Makefile.win install`.

## The settings in .env

- `VERIKYB_DATABASE_URL`: where every table lives; the API creates them when it first starts. A
  database records whether development or production first used it, and the API refuses one marked
  for the other, so never point a development run at production's database.
- `VERIKYB_TEST_DATABASE_URL`: a server on this machine for the tests and the evaluations, which
  create and drop their own databases there. They refuse to run against anything else.
- `VERIKYB_WEB_SECURE_COOKIES=false`: the session cookie is otherwise sent over HTTPS only, and
  some browsers drop it on `http://`, so signing in seems to do nothing.

[.env.example](../.env.example) lists every setting. Copy only the lines you have values for: its
placeholders (`xx`) would be used as real keys.

## Without make

In two terminals, from the repository:

```
uv sync --locked
uv run --env-file .env uvicorn verikyb.api.app:create_app --factory --port 8000
uv run --env-file .env flask --app verikyb.web.app:create_app run --port 5000
```

The `verikyb` command drives the same pipeline without the UI, for example
`uv run verikyb run "Ardent Freight Services Ltd" --jurisdiction GB`. `uv run verikyb --help`
lists its commands.

## Companies to try

The synthetic world has ten customers, each built to show one case. Create a request with the name
(or the number) and the jurisdiction.

| Company | Jurisdiction | Number | What it shows |
| --- | --- | --- | --- |
| Larkfield Ventures Ltd | United Kingdom | 99000101 | Ownership three levels deep |
| Quillon Trade Finance Ltd | United Kingdom | 99000102 | Circular ownership |
| Ardent Freight Services Ltd | United Kingdom | 99000103 | Director shared with a sanctioned company |
| Brookmere Analytics Ltd | United Kingdom | 99000104 | Name close to a sanctioned person, but a different person |
| Calder & Finch Payments Ltd | United Kingdom | 99000105 | Overdue accounts; small company that files a balance sheet only |
| Hollin Bay Money Ltd | United Kingdom | 99000106 | FCA permissions changed since the last review |
| Saraswati Agro Exports Private Limited | India | U46201MH2016PTC990107 | Transliterated name variant |
| Vindhya Textiles Private Limited | India | U13209MP2018PTC990108 | Missing GST certificate |
| Konkan Spice Traders Private Limited | India | U46309GA2015PTC990109 | Expired document |
| Deccan Polymer Works Private Limited | India | U22209MH2017PTC990110 | Address on the document differs from the registry |

The document cases need the customer's documents. `make data` draws them into
`data/synthetic/documents/`, each file named by the company's number, ready to upload on the
*New request* form.

## More data, real firms and models

- `make data` builds the synthetic documents and downloads the public sanctions lists (network, no
  key). It skips a list downloaded less than a day ago, and prints the policies to save by hand
  (the FATF and RBI sites block scripts). Without the lists, screening uses the synthetic list only
  and says which lists are missing.
- `make record` records the real demo firms (`config/demo_set.yaml`) from the live APIs into
  `data/fixtures/`: GLEIF always, and SEC EDGAR, Companies House and the FCA register when their
  keys are in `.env`, the only place it reads them from. The tests replay those recordings offline.
- A model key in `.env` (see `.env.example`) turns on the model steps: reading documents, judging
  screening hits, writing the report and answering in the chat. Model routes are in
  `config/models.yaml`.

## Users and sign-in

People sign in with a username and password. Admins create accounts in the admin console: the new
user is emailed a temporary password, which works for 7 days and must be replaced at the first
sign-in. Five wrong passwords in a row lock an account for 15 minutes; an admin's password reset
lifts the lock. Deactivating a user, giving them another role or resetting their password signs
them out at once.

Production starts with no accounts. Create the first admin from the command line, which prints a
temporary password once:

```
uv run verikyb users create-admin --username asha --email asha@example.com --name "Asha Rao"
```

The emails go through any SMTP server (Gmail, Brevo, SendGrid, Office 365), set in `.env`:
`VERIKYB_SMTP_HOST`, `VERIKYB_SMTP_PORT`, `VERIKYB_SMTP_USERNAME`, `VERIKYB_SMTP_PASSWORD`,
`VERIKYB_SMTP_SENDER`, and `VERIKYB_PUBLIC_URL` for the sign-in link. Without a server, or if it
refuses, the console shows the admin the temporary password once, to pass on in person.

## Production

With `VERIKYB_ENVIRONMENT=production` it starts clean, and nothing of the demo reaches it:

- Its database is marked production when `verikyb db upgrade` first runs on it, and refuses a
  development run. It has no demo accounts, and its first request is KYB-01.
- It never reads `data/fixtures/`, the demo's recordings and synthetic world. The sources answer
  live, so the API needs their keys to start (`VERIKYB_COMPANIES_HOUSE_API_KEY`,
  `VERIKYB_FCA_EMAIL`, `VERIKYB_FCA_API_KEY`, `VERIKYB_SEC_USER_AGENT`). It keeps its own copy of
  each answer in `data/cache/` (`VERIKYB_CACHE_DIR`), reused for `VERIKYB_CACHE_TTL_HOURS` and
  served when a source is down or busy.
- India is not offered: its registry here is the demo's synthetic stand-in. Requests are for UK
  companies.
- Every customer is screened, against the downloaded lists only. Put them in
  `VERIKYB_SANCTIONS_DIR`: `uv run python data/scripts/download.py` writes them to
  `data/processed/sanctions/`. Each screening says which lists it could not search.
- `VERIKYB_DEMO_MODE=true`, `VERIKYB_SOURCES=replay` or `VERIKYB_SCREEN_REAL_FIRMS=false` there
  stops it at start-up, naming the setting.
