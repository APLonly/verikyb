# Screen map

Every page is server-rendered. HTMX swaps a tab's content without a full reload, but every tab
still has its own URL, so it can be bookmarked and shared. A table of more than five rows shows five
at a time, with Previous and Next under it. Request IDs look like `KYB-01`.

```mermaid
flowchart LR
    Home["/ : where the work stands"] --> Login["/login : username and password"]
    Login --> DD["/due-diligence/ : requests, filters"]
    DD --> New["/due-diligence/new : create, upload"]
    New --> DDTabs["/due-diligence/KYB-01/summary<br/>/questionnaire /report<br/>(+ report.pdf)"]
    DD --> DDTabs
    Login --> Cust["/customers/ : one row per request"]
    Cust --> CTabs["/customers/KYB-01/summary<br/>/profile /finances /risks<br/>/insights /concentration"]
    DDTabs <--> CTabs
```

## Pages

| Page | Method | URL | What it shows |
| --- | --- | --- | --- |
| Home | GET | `/` | To a visitor, what VeriKYB is; signed in, how many requests are at each stage, what waits for a review and the latest requests; open without signing in |
| Health | GET | `/health` | For the platform's probes: the UI is up; open without signing in |
| Sign in | GET | `/login` | Username and password, and in demo mode the demo users, one button each; open without signing in |
| Change password | GET | `/account/password` | The current or temporary password, then the new one twice; an account on a temporary password is sent here before any other page |
| KYB requests | GET | `/due-diligence/` | Every request, newest first, filtered by search, status, risk tier and assignee (the filters stay in the URL) |
| New KYB request | GET | `/due-diligence/new` | Customer name, company number, jurisdiction and up to five documents (PDF, PNG or JPEG) |
| A request | GET | `/due-diligence/KYB-01` | Redirects to its summary tab |
| Report PDF | GET | `/due-diligence/KYB-01/report.pdf` | The report as a PDF, named with `-draft` until a decision is submitted |
| Customers | GET | `/customers/` | One customer per request, newest first, searched by name, company number or request ID |
| A customer | GET | `/customers/KYB-01` | Redirects to its summary tab |
| Library | GET | `/library/` | The documents admins uploaded for the agents and the chat to search, with whether each is indexed; everyone signed in reads and downloads them, admins also upload, index again and delete |
| A library document | GET | `/library/<document_id>/file` | The document's file, always as an attachment |
| Admin console | GET | `/admin/` | Redirects to its users; admins only |
| Users | GET | `/admin/users` | Every account, filtered by search, role and status |
| New user | GET | `/admin/users/new` | Full name, email, username and role; the user is emailed a temporary password |
| Spend | GET | `/admin/spend` | Whether the language models answer, and if not, why; what they cost: today, this month and the last 7, 30 or 90 days, by day (a chart and its table), by model, user, request and purpose; the models with no price; each model's price |
| Reports | GET | `/admin/reports` | Requests created in the last 7, 30, 90 or 365 days: created, decided, open and stopped; turnaround; overrides; spend per request; by week (a chart and its table), status, decision and risk tier; each analyst's and reviewer's work; the two exports |
| Settings | GET | `/admin/settings` | The run limits (tokens and model calls one run may use), their defaults, and every change with who made it |
| A user | GET | `/admin/users/<username>` | Edit the name, email and role; deactivate or activate; reset the password; delete; and the account's history |

Any other URL gets a "page not found" page; the header's links still lead back.

## Workspace tabs

Each request has nine tabs in two workspaces. Every tab shows the request ID and status in the
header, and beside it your own chat about the customer, the same on every tab. The three due
diligence tabs also show the decision panel.

| Workspace | Tab | URL | What it shows |
| --- | --- | --- | --- |
| Due diligence | Summary | `/due-diligence/KYB-01/summary` | The customer, the suggested risk tier, the agents' live progress, open issues, screening and news, documents checked against the registry, the audit trail |
| Due diligence | KYB questionnaire | `/due-diligence/KYB-01/questionnaire` | 25 questions in six sections, each answer with its evidence; an analyst corrects one in place, with a reason |
| Due diligence | Due diligence report | `/due-diligence/KYB-01/report` | The report as the PDF has it, with the download |
| Customer | Summary | `/customers/KYB-01/summary` | Identifiers, regulatory status, key financials, the top three open risks |
| Customer | Profile | `/customers/KYB-01/profile` | The corporate hierarchy (a graph with a table beside it), persons with significant control, directors and officers, identifiers, FCA permissions |
| Customer | Finances | `/customers/KYB-01/finances` | Up to five years of filed figures and ratios, as charts and tables, and a US-listed parent's figures from SEC EDGAR |
| Customer | Risks | `/customers/KYB-01/risks` | Every risk flag, most severe first, with the policy rule it applies |
| Customer | Insights | `/customers/KYB-01/insights` | What the agents noticed, each with its evidence |
| Customer | Concentration | `/customers/KYB-01/concentration` | Ownership, geography and sector concentration, and the portfolio's |

## Demo users

| User | Persona | What they can do |
| --- | --- | --- |
| analyst-1 | Analyst | Create requests, correct questionnaire answers, confirm which company a request is about, retry a stopped run |
| analyst-2 | Analyst | The same: a second analyst, to see requests assigned to someone else |
| reviewer-1 | Reviewer | Decide, choose a different risk tier with a reason, clear a risk flag with a reason |
| reviewer-2 | Reviewer | The same: the second, different reviewer a high-risk approval needs |
| admin-1 | Admin | All that an analyst and a reviewer can do, and the admin console: users, spend, reports, settings and the library. A high-risk approval still needs a second person |

These five exist only in demo mode, which is development's default and refused in production;
they have no password and sign in from the buttons on the sign-in page. Everyone signed in can see
every request page and use the chat; only an admin opens the admin console. The pages hide what a
persona cannot do, and the API refuses it anyway.

## Behind the pages

What the pages' forms, HTMX and live updates call. None of these is a page of its own.

| Method | URL | What it does |
| --- | --- | --- |
| POST | `/login` | Signs in with a username and password, or as the chosen demo user |
| POST | `/account/password` | Changes one's own password; every other session of the account ends |
| POST | `/logout` | Signs out |
| POST | `/due-diligence/` | Creates a request with its documents, then opens its summary |
| PUT, POST | `/due-diligence/KYB-01/answers/<question_id>` | Saves an analyst's corrected answer (PUT from HTMX returns the row, POST without JavaScript reloads the page) |
| POST | `/due-diligence/KYB-01/decision` | A reviewer's decision |
| POST | `/due-diligence/KYB-01/second-review` | The second reviewer signs off a high-risk approval or sends it back |
| POST | `/due-diligence/KYB-01/flags/<flag_id>/clear` | A reviewer clears a risk flag, with a reason |
| POST | `/due-diligence/KYB-01/entity` | An analyst confirms which company the request is about, or none of them |
| POST | `/due-diligence/KYB-01/retry` | Runs a stopped request again, from where it stopped |
| GET | `/due-diligence/KYB-01/events` | The run's progress as server-sent events, which the summary shows live |
| POST | `/chat/<workspace>/KYB-01/<tab>` | Asks the chat beside a tab (`<workspace>` is `due-diligence` or `customer`) |
| GET | `/chat/<workspace>/KYB-01/<tab>/<message_id>` | The bubble an answer streams into, which *Try again* puts back in the page |
| GET | `/chat/<workspace>/KYB-01/<tab>/<message_id>/answer` | The answer, streamed as server-sent events |
| POST | `/library/` | An admin uploads a document (PDF, Markdown or text), indexed in the background |
| POST | `/library/<document_id>/reindex` | An admin indexes a document again |
| POST | `/library/<document_id>/delete` | An admin takes a document out of the library and of search, once confirmed |
| POST | `/admin/users` | Creates a user and emails the temporary password, or shows it once if no email could go |
| POST | `/admin/users/<username>` | Saves the user's name, email and role (a new role signs them out) |
| POST | `/admin/users/<username>/active` | Deactivates the user (signed out at once) or activates them |
| POST | `/admin/users/<username>/reset-password` | Issues a new temporary password, emailed or shown once, and lifts a lock |
| GET | `/admin/reports/requests.csv` | Every request of the period, one row each with its spend, as CSV (recorded) |
| GET | `/admin/reports/chat.jsonl` | Every chat question of the period with its answer and citations, as JSON Lines for QA and training (recorded) |
| POST | `/admin/settings` | Sets the run limits, from the next run on |
| POST | `/admin/models/check` | Asks each task's model something trivial, now, and shows which answered |
| POST | `/admin/prices` | Sets a model's price per million tokens, from a day on (today unless given); a model's first price also covers the calls before it |
| POST | `/admin/users/<username>/delete` | Deletes the user, once the username is typed again; the name stays reserved |
