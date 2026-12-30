# Company Intelligence Agent

An automated system that researches companies and decides how well they fit a target customer profile.

You add a company to a Google Sheet. The application notices the new row, opens the company website in a real browser, collects evidence from other public sources, stores everything in PostgreSQL, asks an AI model for a structured verdict and writes the result back to the same row. Nobody has to start anything.

## Try it

**Live application:** https://company-intelligence-agent-4nif.onrender.com ([API documentation](https://company-intelligence-agent-4nif.onrender.com/docs))

1. Open the live application first, so that the service is awake. The first load can take about a minute.
2. Open the shared Google Sheet (its link is in the project submission) and add a company name and website in the next empty row.
3. Leave Status empty or choose Pending. The status changes to Processing, then Completed or Failed. Allow up to 3 minutes for the row to be noticed and about 4 minutes for the research.
4. Read the verdict, reasoning and evidence links in the same row.

The service checks the sheet every 3 minutes while it is awake. The free hosting plan puts it to sleep after 15 minutes without visitors. A GitHub Actions schedule wakes it, and opening the live address does the same at once (allow about a minute for the first response).

To research a completed company again, set its Status to `Refresh`.

## How it works

```mermaid
flowchart LR
    S[Google Sheet] ==>|pending rows| O[Orchestrator]
    G[GitHub Actions schedule] ==>|POST /run| O
    T[Internal scheduler] ==> O
    O ==> B[Playwright browser: company website]
    O ==> E[External sources]
    B ==> D[(PostgreSQL)]
    E ==> D
    D ==>|numbered evidence| A[Gemini]
    A ==> V[Validator and scoring rubric]
    V ==> D
    V ==>|verdict| S
```

| Folder | Responsibility |
|-|-|
| `app/research` | Browser visits, page selection, signal extraction, external sources |
| `app/ai` | Qualification criteria, prompt, Gemini client, output validation |
| `app/integrations` | Google Sheets input and output |
| `app/database` | Schema, connection, queries |
| `app/pipeline` | Run control and the internal scheduler |
| `app/api` | HTTP endpoints |
| `scripts` | Command line research and the trigger used by GitHub Actions |

### Research sources

| Source | How it is collected | What it gives |
|-|-|-|
| Company website, up to 7 pages | Playwright browser | Overview, products, customers, size, locations, contacts, announcements |
| Careers page or job board | Playwright browser | Open roles and hiring activity |
| Page code, resources and headers | Playwright browser | Technologies in use |
| Google News feed | HTTP | Recent coverage from the last year |
| Wikidata and Wikipedia | HTTP | Headquarters, headcount, industry. Used only if the entry lists the same website |
| Public DNS records | HTTP | Business tools such as mail, CRM and support platforms |
| Hacker News archive | HTTP | Public discussion of pages on the company domain |

Every signal is stored with its source address, source type and collection time. The application reads `robots.txt`, identifies itself in its user agent and never tries to get around a site that blocks automation.

## Qualification criteria

Companies are assessed as prospective customers for two offers: AI and workflow automation services, and B2B SaaS business software. Each offer gets its own score from 0 to 100. The overall verdict comes from five weighted criteria that the AI scores from 0 to 5.

| Criterion | Weight | Question |
|-|-|-|
| Business relevance | 25 | Does it run processes that automation or software typically improves? |
| Company size | 15 | Is the operation large enough to need and pay for these solutions? |
| Growth signals | 15 | Is it expanding through hiring, markets, launches or funding? |
| Technology adoption | 15 | Does it already use modern software? |
| Business opportunities | 30 | Can specific opportunities be named from the evidence? |

| Verdict | Rule |
|-|-|
| High | Fit score of 70 or more |
| Medium | Fit score from 45 to 69 |
| Low | Fit score below 45. The evidence shows a poor fit |
| Insufficient Evidence | There is too little public information for a fair score. This does not mean unsuitable |

**Fit and confidence are different numbers.** Fit says how suitable the company is. Confidence says how sure the system is, and it is limited by how many kinds of source were found. One source type allows at most 55 percent.

To change the target profile, edit `app/ai/criteria.py`.

### Keeping the AI honest

* The model sees only collected evidence, numbered S1, S2 and so on, and has to cite it.
* A claim that cites a missing id, or states a number that is not in the cited evidence, is rejected.
* The application recalculates the fit score. A label that does not match the score is rejected.
* A rejected answer is sent back once with the list of problems. After a second pass, unsupported claims are removed and the rubric sets the label. If nothing valid is left, the company is marked Failed.
* Page text is treated as untrusted data, so instructions hidden on a website are not followed.
* With no usable evidence the model is not called at all, because it could only guess.

## API

| Endpoint | Method | Purpose |
|-|-|-|
| `/` | GET | Small monitoring page that can start a run and set the schedule. Both need the token, except when `HOST` is `127.0.0.1` |
| `/health` | GET | Application, database and configuration status |
| `/run` | POST | Start a run. Needs the token |
| `/schedule` | PUT | Change how often the sheet is checked, from 1 to 1440 minutes, or `null` for never. Needs the token |
| `/status` | GET | Current run, its stage and the next scheduled check |
| `/companies` | GET | Researched companies. Filters: `qualification`, `status`, `limit`, `offset` |
| `/companies/{id}` | GET | Verdict, evidence, earlier verdicts and errors |
| `/runs` | GET | Execution history |
| `/runs/{id}` | GET | One run with its errors |
| `/docs` | GET | Interactive documentation |

```bash
curl -X POST -H "Authorization: Bearer $RUN_API_TOKEN" https://YOUR_APP/run
```

## Failure handling

| Situation | Behaviour |
|-|-|
| Website down or timing out | Logged, retried up to 3 times with growing delays, other companies continue |
| Website still down on the last attempt | External sources are used if they describe the company, and the row says so |
| Website blocks automation | Respected. External sources are used and the row says so |
| Invalid or missing website | Row marked Failed with the reason. Checked again as soon as the input is edited |
| AI rate limit | Waits as long as the API asks, then moves to the next model in the list |
| AI failure after research | Evidence is kept, so the next attempt does not browse again |
| Database unavailable | The run stops safely and nothing is marked Completed |
| Google Sheets failure | Retried. The saved verdict is written on the next run without new research |
| Duplicate company | The existing verdict is reused for 30 days |
| Restart during a run | The run is marked Interrupted and its companies are resumed, with a limit on attempts |
| Rows moved during research | The row is located again by name and website before writing |

A row becomes Completed only after its verdict is committed to the database.

## Why these choices

| Choice | Why I picked it | What it costs |
|-|-|-|
| Python and FastAPI | One language covers the browser, the AI calls and the API. FastAPI also generates the interactive documentation | Research is slow, so it has to run in the background instead of inside a request |
| Playwright | Many company sites build their pages with JavaScript, which a plain HTTP call does not see | A browser needs a lot of memory, so companies are researched one at a time |
| PostgreSQL on Supabase | Companies, evidence, verdicts and runs are related, so a relational database fits. The data is kept apart from the app and survives a restart or redeploy | One more service to depend on |
| Gemini | It has a free tier and can return JSON that follows a fixed schema | Free models can be slow or rate limited, so the app retries and then tries another model |
| Google service account | The app signs in as itself, and only sheets shared with it can be opened | The sheet has to be shared with it once |
| Docker on Render | The browser and its system libraries are packaged with the app, and the free plan gives a public address | The free plan sleeps after 15 minutes without visitors |
| Two schedulers | The internal one notices new rows within minutes. GitHub Actions wakes the app when it is asleep | GitHub may start late, so a row can wait an hour or more if nobody opens the app |

The most important decision was not to trust the AI with the final answer. It scores five criteria and cites evidence. The code then checks the citations, calculates the fit score and limits the confidence.

## What I would change next

1. **Keep the service awake.** On a paid plan, new rows would never wait for the app to wake up.
2. **Research several companies at once.** A job queue with separate workers would handle long lists faster.
3. **Measure the verdicts.** I would label a set of companies by hand, compare them with the AI and adjust the weights. The current weights are my judgment.
4. **Clean the evidence further.** In a test run, the app collected a placeholder email address, and the AI reported a conflict that was not a real one.
5. **Match news more strictly.** News is matched by company name, so a common name can bring in unrelated articles.
6. **Add database migrations.** Tables are created on first start, but later changes to them would have to be made by hand.

## Setup

You need Python 3.12, a PostgreSQL database, a Google service account and a Gemini API key. All of them have free tiers.

1. **Google Sheets.** In Google Cloud, create a project, enable the Google Sheets API, create a service account and download a JSON key. Create a spreadsheet with a tab named `Companies` and the headers `Company Name`, `Website`, `Industry`, `Location`, `Status`. Share it with the service account email as Editor. Result columns are added automatically.
2. **Gemini.** Create an API key in Google AI Studio.
3. **PostgreSQL.** In Supabase, create a project and copy the Session pooler connection string. Tables are created on first start.
4. **Configuration.** Copy `.env.example` to `.env` and fill in the values. Then run `python -m scripts.check_setup` to test every connection and `python -m scripts.setup_sheet samples` to format the sheet and add sample companies.

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements-dev.txt
playwright install chromium-headless-shell
python -m app.main
```

On Windows the second line is `.venv\Scripts\activate`. The application runs at http://localhost:8000.

Set `HOST=127.0.0.1` to accept connections from your own computer only. Runs and schedule changes then need no token. Never set it on a public deployment.

To see the research step alone, without any credentials:

```bash
python -m scripts.research_once "Example" example.com
```

A schedule saved on the monitoring page is kept in the database and takes priority over `SCHEDULER_INTERVAL_MINUTES`. A copy started with `SCHEDULER_ENABLED=false` begins with checks off and never saves a schedule, so it cannot change the one of a deployment that shares its database.

### Docker

```bash
docker build -t company-intelligence-agent .
docker run -p 8000:8000 -v "$(pwd)/.env:/srv/.env:ro" company-intelligence-agent
```

### Deploy to Render

Create a Blueprint from this repository. Render reads `render.yaml` and asks for the secret values. `python -m scripts.export_env` writes them to `deploy.env`, ready to paste. Any other host that runs Docker images works too.

### GitHub Actions

| Workflow | Purpose |
|-|-|
| `ci.yml` | Lint, tests on PostgreSQL with a real browser, Docker build and a run with 512 MB of memory |
| `scheduler.yml` | Every hour: triggers the deployed backend, waits for the run and fails visibly when it fails |

Add two repository secrets for the scheduler: `APP_URL` and `RUN_API_TOKEN`. GitHub may start scheduled jobs late when it is busy. The schedule is hourly because a shorter one would keep the service awake all month and use up the free hours of the hosting plan. On a paid plan, shorten it in `scheduler.yml`.

## Tests

```bash
pytest
ruff check .
```

Tests use SQLite unless `TEST_DATABASE_URL` points to a PostgreSQL database. That database is emptied, so never use a real one.

## Known limits

* Evidence comes from public pages in the languages the model can read. Facts behind a login are not collected.
* News is matched by company name. The model is told to ignore items about other organisations with the same name, and reports doubtful ones.
* Anyone with edit access to the sheet can change its content. The database keeps the full history.
