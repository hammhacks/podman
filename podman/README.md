# Podman

![Podman logo: a green alien in a glass-domed space pod](assets/podman-128.png)

A Postman-style API client written in pure Python (standard library only, nothing to `pip install`).
It comes set up for the **Coupa Core API**.

The logo is drawn in code by `pm_logo.py`. Run `python pm_logo.py` to regenerate the PNG and `.ico`
files in `assets/` after changing it.

## Start it

```
python podman.py
```

Other ways to start it:
- **A clickable Podman icon:** run this once in this folder:
  ```
  python podman.py shortcut
  ```
  It makes a **Podman** shortcut with the alien icon here; double-click it to open the app with no console
  window. Add `--desktop` and/or `--start-menu` to put the shortcut there too. The shortcut holds this
  computer's paths, so run the command again after moving the folder or on another PC. To pin Podman,
  right-click the shortcut > *Pin to Start*, or open it and right-click its taskbar icon > *Pin to taskbar*.
- Double-click **`podman.pyw`** to open it without a console window (it shows the plain Python icon).
- Add this folder to your PATH and type **`podman`** (this uses `podman.bat`). If Red Hat's Podman
  container tool is also installed, whichever folder comes first on PATH wins the `podman` command.

On first launch Podman loads the **Coupa Core API** collection and two environments,
**Coupa - Sandbox** and **Coupa - Production**.

## Connect to Coupa

Environments use the same variables as **Coupa's own Postman collection**, so environments exported
from Postman for Coupa import directly:

| Variable | You fill in | Example |
|---|---|---|
| `URL` | yes | `https://yourcompany-test.coupahost.com/api` (note the `/api`) |
| `token_url` | yes | `https://yourcompany-test.coupahost.com/oauth2/token` |
| `client_id`, `client_secret` | yes | from Coupa *Setup → OAuth2/OpenID Connect Clients* (client credentials grant) |
| `scope` | yes | the scopes granted to that client, separated by spaces |
| `access_token` | no, Podman sets it | protected, like the client secret |
| `token_life_time` | no, Podman sets it | when the token expires, in epoch milliseconds |

1. Open **Environments → Manage** (or press Ctrl+E), pick *Coupa - Sandbox* and fill in the first five.
2. Choose the environment from the dropdown at the top right.
3. Open a request, for example *Invoices / List Invoices*, and press **Send** (Ctrl+Enter).

Requests look like `{{URL}}/invoices` and send `Authorization: Bearer {{access_token}}` (inherited from
the collection). Before sending any request that uses `{{access_token}}`, Podman checks
`token_life_time`. If the token is missing or expires within a minute, Podman gets a new one from
`token_url` (client credentials) and saves `access_token` and `token_life_time`. This is the job
the JavaScript pre-request script does in Coupa's Postman collection, so that collection works in
Podman without the script. To debug credential or scope problems, send *Auth / Get Access Token (debug)*.
**Settings → Clear cached OAuth tokens** makes the next request fetch a fresh token.

Workspaces from earlier versions (`coupa_base_url`, `coupa_client_id`, …) are converted
automatically the first time this version starts. A copy of the old file is kept as
`workspace.before-coupa-format.json`, and saved credentials keep working.

If you use legacy API keys, set the auth type to **API Key** with Key = `X-COUPA-API-KEY` and Add to = header.

## Protected credentials

These variables are always protected:
- every environment or global variable whose Type is **secret**
- any variable whose name ends in `client_id`, `client_secret`, `secret`, `password`, `api_key` or `access_token`

What protection means:
- **Encrypted, not hashed.** Coupa needs the real secret, so a one-way hash can't work. Values are
  encrypted with **Windows DPAPI**, which ties them to your Windows account on this computer.
  `workspace.json` only holds the encrypted data. Copied to another PC or another Windows account,
  it can't be decrypted.
- **Write-only.** The Value column shows "🔒 protected". Double-click it to enter a new value; the
  current value is never shown. Bulk Edit shows `<protected>`. If you turn protection off, the value
  is erased, not revealed.
- **Never exported.** Environment, globals and bundle exports leave these values blank.
  If you re-import your own export, the values already stored on your PC are kept.
- **Hidden everywhere else.** Scripts see `••••••••` and can't change or remove protected values.
  Request Sent, the Console, cURL and Runner reports show `••••••••` too.
- **Bound to hosts.** When you enter a value you list the host(s) it may go to, for example
  `yourcompany.coupahost.com` or `*.coupahost.com`. A request or token request to any other host is
  blocked. The host list is stored inside the encrypted data, so editing the JSON can't widen it.
  Redirects aren't followed when a protected value is sent.
- **Older and imported files are encrypted automatically.** Plain-text values in an older workspace
  or an imported Postman environment are encrypted on load, bound to the host of `URL` or `token_url` (or `*base_url`).

Limits:
- **Your own Windows account can still decrypt it.** Anyone logged in as you could write their own
  code to call DPAPI. To keep a credential away from the person using the app entirely, issue tokens
  from a server instead, or give each user their own Coupa OAuth client with only the scopes they need.
- **Values typed straight into an Auth tab aren't protected.** Use `{{variables}}` there instead.

## Import and export (Postman compatible)

| Action | Where | File |
|---|---|---|
| Import collections, environments, globals or bundles | File → Import (Ctrl+O), or `python podman.py import <files>` | `*.json`, `*.postman`, `*.postman_collection`, `*.postman_environment` |
| Export a collection | right-click a collection → Export | `Name.postman_collection.json` (Postman v2.1) |
| Export for Postman | right-click → Export for Postman | same format, with Python scripts removed |
| Export an environment | Environments → Export | `Name.postman_environment.json` |
| Export everything | File → Export Everything | `podman-workspace.postman` (all collections, environments and globals) |

- Re-importing a collection or environment with the same id **updates** the existing copy, so you
  don't get duplicates.
- Collections exported from Postman (v2.0 or v2.1) import directly. Auth types Podman doesn't support
  (AWS, NTLM and similar) and Postman **JavaScript** scripts are kept in the file but not run.
  To see the JavaScript so you can port it, use Scripts → *View imported JavaScript*.
  One exception: `pm.request.headers.add({ key: 'ACCEPT', value: pm.variables.get("ACCEPT") })`-style
  lines in pre-request scripts *are* applied, at collection, folder and request level. That's how Coupa's
  collection sets `Accept` and `Content-Type` on every request. A header the request defines itself
  takes priority, and a script's `Content-Type` is only used for raw bodies. The Console shows each
  header added this way.
- Exported environments and bundles leave protected values (client ID, client secret) blank.
  See *Protected credentials* above.

The `samples/` folder has the Coupa collection and environments as Postman files, plus a sample
data CSV for the Runner.

## Features

- **Tabs**: clicking a request in the sidebar opens it in its own tab, or switches to its tab if it's
  already open. Each tab keeps its last response, and tabs can send at the same time.
  - Shortcuts: Ctrl+W closes the tab, Ctrl+Tab and Ctrl+Shift+Tab move between tabs, and middle-click or ✕ closes a tab.
  - Right-click a tab to close other tabs, tabs to the right, or all tabs. **+** creates a request and **▾** lists every open tab.
  - Open tabs come back the next time you start Podman.
- **Requests**: any method; Params ↔ URL stay in sync; Headers with presets and bulk edit; bodies as raw
  (JSON/XML/text), x-www-form-urlencoded or form-data (including file uploads, for example Coupa attachments).
- **Auth**: Inherit, No Auth, Bearer, Basic, API Key, and OAuth 2.0 (client credentials or password grant).
  Auth can be set on the collection, a folder or a request.
- **Path variables**: put `:name` in the URL path, for example `{{URL}}/invoices/:id`.
  A **Path Variables** table shows up under Params with one row per `:name`; fill in the value
  (plain text or a `{{variable}}`) and send. Values are URL-encoded, and a path variable with no
  value stops the request with a message instead of sending `:id` literally. They're stored in
  Postman's `url.variable` format, so they import from and export to Postman unchanged.
- **Variables**: `{{var}}` everywhere. Precedence is global < collection < environment < data row < local.
  Dynamic variables: `{{$guid}}`, `{{$timestamp}}`, `{{$isoTimestamp}}`, `{{$randomInt}}`, `{{$today}}`.
- **Response viewer**: pretty JSON and XML, find, headers, test results, the exact request sent, and a console.
  - **Pretty / Raw** switches between the beautified body (2-space indent) and the body exactly as received.
  - **Folding**: in Pretty view, click the ▾ / ▸ arrow beside any `{`, `[` or XML element to collapse or expand it.
    A collapsed block shows a summary such as `{ … 6 keys },` or `<invoice-line> … 4 children </invoice-line>`.
  - **Collapse All** folds everything except the outer list or object, so a list of results shows one line per
    record; **Expand All** opens everything again.
  - **Find** also searches collapsed blocks and opens the ones that hide each match.
  - **Copy**: Copy Body and Ctrl+C give clean JSON/XML (no arrows or summaries, and collapsed parts included).
  - Bodies with more than 50,000 blocks are shown pretty but without folding, to keep the viewer fast.
  - The request Body tab's **Beautify** button indents JSON or XML request bodies the same way.
- **cURL**: the *</> cURL* button copies the current request as a curl command.
- **Python scripts**: pre-request and test scripts at the collection, folder and request level,
  using a Postman-like `pm` object. See Help → Scripting help.

  ```python
  pm.test("Status is 200", pm.response.code == 200)
  pm.environment.set("invoice_id", pm.response.json()[0]["id"])
  ```

## Themes

Choose a theme from **Settings → Theme**. It applies right away, with no restart, and is remembered.

| Theme | Look |
|---|---|
| Light | the default: light grey with blue accents |
| Dark | dark grey surfaces, softer text, and a dark Windows title bar |
| High contrast | black background, white text, yellow accents and focus, for accessibility |
| Windows native | standard Windows 11 controls (buttons and tabs aren't colored) |
| Match Windows | Light or Dark, following *Windows Settings → Personalization → Colors*, and switching within a few seconds when you change it |

To change the colors themselves, edit the palettes at the top of `pm_theme.py`. Each theme is a
dictionary of named colors (`bg`, `surface`, `accent`, `m_GET`, and so on).

## Runner

**Runner** (Ctrl+R), or right-click a collection or folder and choose **Run…**

- Choose which requests to run, plus the environment, number of iterations and delay between requests.
- A **data file** (CSV or JSON) runs one iteration per row; each column becomes a `{{variable}}`.
- `pm.execution.setNextRequest("name")` lets you branch or loop. The
  *Runner: Paginate Invoices* folder uses it to page through every Coupa invoice, 50 at a time
  (`max_pages` is a collection variable).
- Options: stop on first failure, and keep or discard the variable changes made by scripts.
- Click any result row to see the full response. Export the run as a JSON or CSV report.

## Orchestrator (drag-and-drop flows)

Press **⇢ Orchestrator** to build flows: saved requests chained together without writing code.

1. Drag a request from the left onto the canvas. Double-click adds it after the selected step.
2. Drag from a circle on a step's right edge to the next step. Each circle has one arrow.
3. Click a step to set it up, choose the environment, and press **Run flow**. Click a line in the results to see
   that response.

| Step | What it does | Ways out |
|---|---|---|
| Request | Sends a saved request. *Values to send* fills its `{{variables}}` and `:path` variables; *Save from the response* keeps fields for later steps. | `ok`, `fail` |
| If / else | Compares two values | `yes`, `no` |
| For each | Repeats steps for every record in the last response, a list in a variable, or a CSV/JSON file | `each`, `done` |
| Set variables | `name = value` lines; `name += 50` adds to a number | |
| Wait | Pauses for some seconds | |

**Passing data.** Save a field with `invoice_id = [0].id` (or use **Pick fields…** after one run), then use
`{{invoice_id}}` later. Inside *For each*, use `{{item.id}}`, `{{item.supplier.name}}` and `{{item_number}}`.
`{{last_status}}` and `{{last_count}}` describe the last response.

**Saving many values at once.** `[*]` means "every entry", so one line can save a whole list:

| Save from the response | Gives |
|---|---|
| `po_ids = [*].id` | the ID of every purchase order |
| `line_ids = [*].order-lines[*].id` | the ID of every line of every PO, in one list |
| `supplier_ids = [*].supplier.id` | each supplier on the invoices, once (repeats are left out) |

Use a list in a *For each* (choose *A list in a variable* and type `line_ids`), or send it in one call:
`{{line_ids_joined}}` is `9001,9002,9003` and `{{line_ids_count}}` is `3`. In **Pick fields…**, tick
*From every record* to save a field from all records instead of one. To keep each PO with its lines, put a
*For each* over `item.order-lines` inside a *For each* over the POs.

**Sample flows.** The first time you open the Orchestrator, three flows to start from are added to its **Flow**
list, with the requests they use in a **Podman Samples** collection:
- *Update every PO line*: gets 50 issued POs, saves every line ID, and updates each line. **It changes data:**
  first set the field to write in *Update Purchase Order Line* (the body uses `podman-note` as a placeholder).
- *Get invoices from a CSV*: gets one invoice for each `invoice_id` in `samples\invoice_ids.csv`. Click the
  *For each* step to choose your own file.
- *Look up the suppliers of invoices*: gets 50 invoices, then each of their suppliers once.

A sample you delete stays deleted. **More > Add sample flows** puts back any you deleted; it never overwrites your changes.

**Example: update every approved invoice.** *List Invoices* → *For each* → `each` → *If* `{{item.status}}` equals
`approved` → `yes` → *Update Invoice* with `invoice_id = {{item.id}}`.

**When something goes wrong**
- An error, a 4xx/5xx response or a failed test goes out of `fail`. With nothing connected there, the flow stops.
  *For each* can instead continue with the next record; the flow then still reports the failures.
- A request isn't sent if a value for its URL, values or body is missing, or if an empty value would change which
  record the URL points at.
- Text from responses is always treated as data: quotes, `&` or `{{...}}` in a supplier name can't change the
  request or reveal a credential.
- Flows run for real, including updates to Production, as soon as you press **Run flow**. **Stop** finishes the
  current request first. Nothing is rolled back.
- `pm.setNextRequest()` in a request's script is ignored here; draw an arrow instead.

Flows are saved as you edit, in `%USERPROFILE%\.podman\flows.json`. **More > Export flow** makes a file to share.
It holds no credentials (unless you typed one into a step), and it works for anyone who has the same collection.

Run a flow without the app, or save it as a job:

```
python podman.py flow "Update approved" -e "Coupa - Sandbox" --xlsx result.xlsx
python podman.py job save nightly flow "Update approved" -e "Coupa - Sandbox"
```

## Command line

Everything below uses the collections, environments and encrypted credentials already saved in the app.
With this folder on your PATH you can type `podman` instead of `python podman.py`.

**Commands send exactly what the request says, including POST, PUT and DELETE to Production, without asking
for confirmation.**

### See what's there

```
python podman.py list                  collections, folders, environments and saved jobs
python podman.py list --requests       every request too
python podman.py list "purchase order" find requests by name, folder, method or URL
```

### Send one request

```
python podman.py send "List Invoices" -e "Coupa - Sandbox"
python podman.py send "Get Invoice" -e "Coupa - Sandbox" --var invoice_id=1234
python podman.py send "List Invoices" -e "Coupa - Sandbox" --param status=approved --xlsx invoices.xlsx
```

- Upper and lower case don't matter in names. `-e` is required, so you always choose which Coupa you are calling.
- If several requests share the name, nothing is sent and you get a numbered list. Use more of the path
  (`"Invoices/List Invoices"`), `--folder`, `-c` collection, or `--pick 2`.
- `--var` sets a `{{variable}}` or `:path` variable, `--param` sets a query parameter, and `--body-file` replaces
  the body. These apply to that one send; the saved request doesn't change.
- The response body is printed. `--out file` saves it exactly as received.

### Save a job

Put `job save <name>` in front of any `send` or `run` command:

```
python podman.py job save open-invoices send "List Invoices" -e "Coupa - Sandbox" --xlsx invoices.xlsx
python podman.py job open-invoices
python podman.py job open-invoices --xlsx other.xlsx      change an option for one run
python podman.py job list
python podman.py job delete open-invoices
```

Use `job save <name> --replace ...` to change a job. Jobs are saved in `%USERPROFILE%\.podman\jobs.json` with
full file paths, so they work from any folder and from Task Scheduler (run the task as your own Windows user,
because only you can decrypt your credentials). Jobs are plain text, so names like `client_secret` are refused.

### Export to CSV or Excel

`send` and `run` both take `--csv file.csv` and `--xlsx file.xlsx`. JSON and XML both work.

- Each record is a row, and nested fields become columns such as `supplier.name`.
- Nested lists stay in one cell as JSON. Add `--expand invoice-lines` to get one row per line instead, with the
  invoice's columns repeated (so don't add up invoice totals in that layout).
- Excel files get a sheet per request plus a **Run summary** sheet with every status and error. Amount, total,
  price and quantity columns are numbers; ids and codes stay text, so leading zeros are kept.
- A CSV holds everything in one table, with a `request` column when the rows come from different requests.
- If an output file is open in Excel, Podman says so before sending anything.

`--report file.json` still holds every full response. If the run includes a token request, that includes the token.

### Run a collection or folder (works like Newman)

```
python podman.py run "Coupa Core API" -e "Coupa - Sandbox" --folder Invoices --report run.json
python podman.py run "samples\Coupa Core API.postman_collection.json" -e "samples\Coupa - Sandbox.postman_environment.json" --folder Users
python podman.py run "My Collection" -e "Coupa - Sandbox" -d samples\invoice_ids.csv
```

The data-file example runs the collection once per CSV row. The `invoice_id` column overrides the
environment value for that iteration. (The Coupa *Invoices* folder includes *Mark Invoice Exported*,
which really updates Coupa, so leave it out of data runs unless you mean to update records.)

Options: `-n` iterations, `-d` data file, `--folder` (can repeat), `--delay-request` ms, `--bail`,
`-k` (skip SSL verification), `--timeout`, `--report`, `--csv`, `--xlsx`, `--expand`, `--export-environment`, `--save`.
The exit code is 0 only when every request and test passed, so you can use it in scheduled jobs. A 4xx or 5xx
response counts as a failure unless the request has tests of its own, and `--bail` stops there.

## Where your data lives

Your collections, environments and settings are saved automatically to `%USERPROFILE%\.podman\workspace.json`.
You can change that folder with the `PODMAN_HOME` environment variable.

Upgrading from Pythonman: the first time Podman starts, it copies `%USERPROFILE%\.pythonman` into
`.podman`, protected credentials included (they're tied to your Windows account, not the folder).
The old folder is left in place as a backup; delete it once you're happy.
Settings → *Verify SSL certificates* and *Request timeout* apply to the app and the runner.
