# Threat model

What VeriKYB protects, where an attacker can reach it, what stops them, and what is still left.
It covers the code in this repository as `make run` and the Docker image run it. The image holds
only public and synthetic data. A deployment for real customers needs the remaining risks marked
**before real data** dealt with first.

Paths in the "Where" column are under `src/verikyb/` unless they start with a top-level folder.
`tests/Unit/test_security_docs.py` checks that every path named here exists. That way the table
cannot point at code that has been moved or deleted.

## Assets

- **Customer data:** identifiers (company numbers, PAN, GSTIN, CIN, Aadhaar), people's names and
  addresses, ownership, and uploaded documents.
- **Decisions and their record:** risk tiers, reviewer decisions, edited answers and the audit trail.
- **Secrets:** LLM provider keys, the Companies House, FCA and Langfuse keys, the UI's session key
  and the API token.
- **Model spend** and the service's availability.

## Trust boundaries

```mermaid
flowchart LR
    B[Browser] -- "1: session cookie, CSRF token" --> UI[Flask UI]
    UI -- "2: API token, X-User-Id, X-Persona" --> API[FastAPI + agents]
    API -- "3: outbound, masked text" --> LLM[LLM providers]
    API -- "4: outbound, responses untrusted" --> SRC[Registries, lists, news]
    DOC[Uploaded documents] -- "5: untrusted content" --> API
    CD[Claude Desktop] -- "6: local stdio" --> MCP[MCP tool server]
    API -.-> LF[Langfuse]
```

1. **Browser → UI:** anyone who can reach the UI. Everything they send is untrusted.
2. **UI → API:** the API trusts the user and persona the UI names, but only from a caller that
   holds the shared token (when one is set).
3. **API → models:** what leaves is masked; what comes back is checked before anyone sees it.
4. **API → sources:** registry, list and news responses are parsed into typed models. Their text
   reaches a model only fenced as data.
5. **Documents:** both the bytes and the text are untrusted. The text is screened for planted
   instructions before any model reads it.
6. **Claude Desktop → MCP:** a local process that starts the server itself. Every tool is read-only.

## Threats, defences and what remains

| # | Threat (STRIDE) | Defence in place | Where | Risk that remains |
| --- | --- | --- | --- | --- |
| 1 | **Spoofing:** a caller other than the UI tells the API it is a reviewer | With `VERIKYB_API_TOKEN` set, every call needs `Authorization: Bearer <token>`. It is checked in front of routing, validation and the API docs, in constant time, as bytes. A blank token, or one with spaces around it, is refused when the settings load. Only `/health` stays open | `api/auth.py`, `api/app.py`, `settings.py` | The token is static and shared: it identifies the UI, not the person. Anyone holding it can claim any user and persona. With no token set (the local default), anyone who can reach the API can. **Before real data:** set the token, keep the API off the public network, and add per-user tokens from an identity provider |
| 2 | **Spoofing:** a person signs in as someone else, or a sign-in link sends them to another site | Accounts with passwords stored as scrypt hashes; five wrong passwords lock an account for 15 minutes, and a wrong name gets the same answer, in the same time, as a wrong password. New accounts and resets get a temporary password that expires in 7 days and must be replaced first. The API checks every call's user against the accounts table: an account deactivated, deleted, given another role or a new password is refused on its next call, and the UI ends its session. Demo accounts exist only in development. The session cookie is signed, HttpOnly and SameSite=Lax; after sign-in, only a path on this site is followed | `accounts/passwords.py`, `accounts/store.py`, `api/auth.py`, `web/users.py`, `web/blueprints/auth.py` | **No second factor:** a stolen password is enough. The lock-out is per account, so anyone can lock a known username for 15 minutes, and many names can be tried from one address. A temporary password travels by plain email. Without a session key, a random one is made per process, so sessions end at a restart |
| 3 | **Elevation:** an analyst decides a request, or a reviewer signs off their own high-risk approval | Each route names the personas it accepts. The second reviewer must be someone else, checked by the API route and again by the decision model. An admin may do both roles' work, always recorded as an admin's, but is held to the same rule | `api/dependencies.py`, `api/routes/requests.py`, `models/request.py` | Persona and user come from headers the UI sets, so this rests on threats 1 and 2. Any signed-in persona can read every request and customer: there is no per-customer access list. One admin can create a request and decide it alone, unless it is a high-risk approval: give the role to few people, and look for "(admin)" in the audit trail |
| 4 | **Elevation:** a model approves, submits or re-tiers a request | No tool can write: the MCP tools are registered read-only, and the agents' tools only read. The risk tier comes from rules alone. Decisions come only through the reviewer endpoints. The chat declines to recommend decisions | `mcp_server/server.py`, `agents/tools.py`, `rules/risk_rules.py`, `agents/nodes/risk_officer.py`, `chat/assistant.py` | Model output still feeds the rules' inputs (an extracted document field, a screening adjudication). A wrong one can move the suggested tier, though a reviewer still decides. Possible matches stay "needs review" |
| 5 | **Tampering:** a forged form post (CSRF) | Every form and every HTMX request carries a CSRF token. The cookie is SameSite=Lax and HttpOnly, and Secure while `VERIKYB_WEB_SECURE_COOKIES` is on (the default). A rejected form gets "Form not accepted" and changes nothing | `web/app.py`, `web/templates/base.html`, `web/templates/_macros.html` | Turning Secure off for plain-HTTP local use sends the cookie in clear. Keep it on behind HTTPS |
| 6 | **Repudiation and tampering:** denying an action, or rewriting history | A Postgres trigger rejects UPDATE and DELETE on the audit trail. Each event carries a hash of itself and of the event before, so an edit made past the trigger breaks the chain and `verify` names the event. Every action records user, persona, time, old value, new value and reason. An override or a cleared flag needs a reason | `audit/log.py`, `db/migrations/versions/0001_audit_and_chat.py`, `api/routes/requests.py` | The table's owner can switch the trigger off, or cut events off the end, which leaves no break in the chain: only backups held elsewhere show that. The user recorded is whoever the UI named (threat 1) |
| 7 | **Tampering:** an instruction planted in an uploaded document | Every sentence of a document's text is screened by the injection classifier and patterns. A flagged document is kept from the models and raises a high-severity flag (POL-8.4). The page shows it as "suspected injection, not read", with the flagged text, which is kept out of the chat's prompts too. All untrusted text is fenced as data in every prompt, and templates hold trusted instructions only | `guardrails/injection.py`, `agents/nodes/documents.py`, `agents/nodes/registry_verifier.py`, `llm/prompts/__init__.py`, `chat/context.py` | The classifier misses subtle wording. Pages read by a vision model from their images cannot be screened first; this is reported under "Checks not completed". News headlines, registry text and adjudication candidates are fenced but not screened |
| 8 | **Tampering:** an instruction in a chat question | A question the classifier flags is not answered ("reads as an instruction"). A question asking for a decision gets the decision refusal. An answer counts only when it cites the request's own evidence or parts of its case file; otherwise it is "I don't have evidence for that", or, for a question the page itself suggests, worked out in code. The UI marks it "Not answered" | `chat/assistant.py`, `guardrails/injection.py`, `web/templates/chat/_message.html` | Without a model, wording the patterns miss can get the evidence closest to it rather than a refusal. The chat model never sees secrets or other requests, so a missed injection can only reshuffle this case's evidence |
| 9 | **Tampering:** a model's claim the evidence does not support | Report claims and insights must cite evidence in the case file. Every number must match what it cites or a computed figure. The critic removes the rest and lists it as "Removed by the critic" on the report tab and in the PDF | `guardrails/output_checks.py`, `agents/critic.py`, `reports/render.py` | Only citations and numbers are checked mechanically. A claim can cite real evidence and still misstate it in words; that is measured only by `make judge`, not stopped at run time |
| 10 | **Tampering:** a malicious upload | Only PDF, PNG and JPEG, checked by their first bytes as well as the extension. No more than the size limit (plus one byte) is read. File names are reduced to safe characters and made unique. The UI refuses an oversized form before reading it | `api/routes/requests.py`, `web/app.py`, `web/blueprints/due_diligence.py` | A file with a valid signature can still target a bug in the PDF, image or OCR libraries. They run in the API process, as the image's non-root user, with no further sandbox |
| 11 | **Information disclosure:** identifiers sent to a provider or written to logs | Presidio masks identifiers and contact details in every model call and the reply is unmasked on return. Every log record is masked in the API, the CLI and the MCP server | `ingestion/pii.py`, `llm/gateway.py`, `api/app.py`, `mcp_server/__main__.py` | Names and addresses are not masked, by design: screening compares names. Page images go to vision models unmasked. Recognisers are pattern-based, so unusual formats slip through. **Before real data:** data-processing terms with each provider, or local models |
| 12 | **Information disclosure:** the chat shows another customer's data, or one person's questions to another | A prompt holds one request's case file and evidence, and of the others only what the Concentration tab shows: how many share its group, country or sector, by request ID. A search that mixes requests is refused, not filtered. A conversation is its asker's alone: the API gives the questions and their answers to nobody else, and only the asker's own earlier turns go to the model | `chat/context.py`, `chat/history.py`, `api/routes/chat.py`, `rag/evidence_index.py` | Rests on the request ID in the URL, and on the user the UI names (threat 1). Every signed-in user may open every request (threat 3), and an admin may export every conversation (threat 17) |
| 13 | **Information disclosure:** secrets in the repository, logs or responses | Secrets come only from the environment, as `SecretStr`, which never prints its value. `.env` is git-ignored, and a pre-commit hook detects private keys. Error pages show reasons, not tracebacks, and a refused UI token is logged with how to fix it, not its value | `settings.py`, `.gitignore`, `.pre-commit-config.yaml`, `web/app.py` | The hook finds private-key blocks, not API keys pasted into code. Anyone with shell access to the host can read the environment |
| 14 | **Information disclosure:** cross-site scripting through model output or document text | Jinja escapes everything, and fails on undefined names. Streamed chat text is escaped piece by piece. The PDF escapes text before ReportLab markup. CDN scripts carry SRI hashes | `web/app.py`, `web/blueprints/chat.py`, `reports/pdf.py`, `web/templates/base.html` | No Content-Security-Policy header, so a single escaping slip would not be contained |
| 15 | **Denial of service and spend:** runaway model or tool use, or oversized input | Each run has budgets of tokens, model calls and tool calls. Past them a step degrades and says why. Each source has its own rate limit. Uploads, questions (1,000 characters) and form fields have length limits | `observability/costs.py`, `config.py`, `sources/http.py`, `api/schemas.py` | **Chat has no per-user rate limit and is not charged to any budget.** With model keys, a public demo could run up costs: run it without keys or under a provider spending cap. Open live-status streams each hold a UI thread, so many idle ones could exhaust them |
| 16 | **Tampering through the supply chain:** a poisoned dependency, script or model | `uv.lock` pins every package with hashes. The image installs from the lock offline (`--locked`, `--network=none`) and runs as a non-root user. The uv binary is pinned to a version. CDN scripts are pinned to versions with SRI. The injection classifier is pinned to a commit | `uv.lock`, `Dockerfile`, `web/templates/base.html`, `guardrails/injection.py` | `pyproject.toml` gives lower bounds, so `uv lock --upgrade` takes whatever is newest: there is no release cool-off. The embedding and reranker models download by name, not revision. The base image and the Azure pipeline tasks are pinned by tag or major version, not digest |
| 17 | **Information disclosure:** the admin's exports take every request and every chat conversation out of VeriKYB | Only an admin may export, checked by the API on each call, not only hidden in the UI. Each export is recorded with who took it and how much, in the append-only `admin_events`. The downloads are marked not to be cached, and the CSV keeps a value a spreadsheet would run as a formula as text | `overview.py`, `api/routes/accounts.py`, `web/blueprints/admin.py` | Once downloaded, a file is outside VeriKYB's control: names and case details travel with it. The chat export is not redacted, so it is fit for in-house QA and training, not for sharing |
| 18 | **Tampering:** a document uploaded to the shared library carries text written to steer the agents or the chat | Only an admin may upload, checked by the API, and each upload is recorded. A file is taken by its content, not its name (a PDF must be one; a text file must be UTF-8 text), within a size and page limit. Every passage is screened like a customer's document, at the same threshold, before it is embedded; one that reads as an instruction is kept out of search, and the document says how many were, with an example. Downloads are always attachments, with nosniff, so an uploaded file never runs as this site | `library.py`, `api/routes/library.py`, `guardrails/injection.py` | An instruction the classifier misses reaches the models as policy text, behind the same data fence and citation checks as other evidence. Text inside a PDF's images is not read, so not screened either; a page with no text layer is named on the document, not searched |

## Residual risks, in order

The rightmost column above, ranked by what a real deployment would hit first:

1. **A password alone signs in** (threat 2): no second factor, and no limit on attempts from one
   address. The API still trusts the user the UI names, behind the shared token (threat 1).
2. **Names and page images reach the providers unmasked** (threat 11). Needs data-processing terms,
   or local models.
3. **Chat has no rate limit or budget** (threat 15). Run the public demo without keys, or under a
   spending cap.
4. **Injections the classifier misses** (threats 7 and 8) still meet the data fence, the citation
   rules and read-only tools, but nothing more. Vision-read pages are not screened at all.
5. **The audit trail is only as safe as the database's owner account** (threat 6): it can disable the
   trigger or truncate the table. Keep backups outside the database.
6. **Parsers run in the API process** (threat 10).
7. **No Content-Security-Policy** (threat 14). **Models downloaded by name**, and no release
   cool-off (threat 16).
