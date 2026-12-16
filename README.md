# Power BI Model Documentation Tool

Documents Power BI semantic models: upload a report, review the results, and download them as an Excel workbook or a PDF. It only reads: it never changes the model or the report.

It checks whether the data is ready for reporting, and runs a health check that lists errors, data problems and design issues, with how to fix each one. It also covers tables, columns, measures and their DAX, relationships, hierarchies, row-level security, potentially unused fields, and naming issues.

## Requirements

- Windows with Power BI Desktop
- Python 3.11 or later (64-bit)
- Microsoft's Analysis Services libraries (TOM and ADOMD). The tool looks in the Tabular Editor and DAX Studio folders and in the Windows assembly cache, where SQL Server Management Studio installs them. If yours are elsewhere, set `PBIDOC_TOM_DIR` to that folder.

## Start the app

Double-click **Start App.cmd**. The first run on a new computer sets itself up, which needs an internet connection. The app then opens in your browser.

1. Drop in a `.pbix` file, or a `.zip` of a PBIP project folder.
2. Wait while it is processed. A Power BI Desktop window opens and closes by itself. No account is needed: if a sign-in window appears, it is closed for you.
3. Review the results, then download the Excel or PDF file.

The tool works on a temporary copy, so your own file is never changed, and the copy is deleted afterwards. Everything stays on this computer. Files are processed one at a time.

Keep the black console window open while you use the app. Close it to stop.

## Share it with other people

Double-click **Start Shared App.cmd** instead. The first time, it asks you to choose a password. It then shows the address to give people, such as `http://your-pc-name:8080`. They need only a browser, the address and the password.

- Windows may ask whether to allow Python through the firewall. Allow it on private or domain networks only. Your IT team may need to approve this.
- This computer does the work, so it must stay on, signed in to Windows, and running the app. Power BI Desktop windows open on its screen.
- Files are processed one at a time. People see only the files they upload themselves.
- Score history is shared: it is kept by file name, so someone who uploads a report with the same name sees its earlier scores and row counts.
- The connection is not encrypted. Use it only on a network you trust, or over a VPN, and never open it to the internet.
- To change the password, run `.\.venv\Scripts\python.exe -m pbidoc app --share --new-password`. Add `--port 9000` to use another port.

## Large files

Files can be up to 3 GB. Power BI Desktop loads the whole model into memory, so close other programs before you upload a large one. The app needs free disk space of about three times the file size, plus 2 GB, and says so if there is not enough. Opening a file can take up to 40 minutes before the app gives up.

The rest of this page covers the command line, which documents models you already have open.

## Setup

Run in PowerShell, from this folder:

```powershell
py -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

## Command line

Open a report in Power BI Desktop, wait for it to finish loading, then:

```powershell
# Show the open models
.\.venv\Scripts\python.exe -m pbidoc list

# Document the open model
.\.venv\Scripts\python.exe -m pbidoc document
```

Files are written to the `output` folder, replacing earlier ones with the same name.

| Option | Purpose |
|---|---|
| `--port 50577` | Choose a model when several are open |
| `--all` | Document every open model |
| `--report "C:\path\Sales.pbip"` | Report to check for field usage: a `.pbix`, `.pbip` or `.Report` folder |
| `--format excel` | Write only Excel (or only `pdf`) |
| `--output docs` | Write to another folder |
| `--rules rules.json` | Change the naming rules |

If you opened the report by double-clicking its file, the tool finds that file itself. If you used **File > Open** inside Power BI Desktop, add `--report`. Without it, visuals are not checked.

## Reading the health check

- **Error:** something is broken, such as a measure with an error, or a visual that uses a field the model no longer has.
- **Warning:** results may be wrong or slow, such as rows with no match in a related table.
- **Suggestion:** worth tidying up, such as unused columns and what they take up.

Each measure is run once with no filters, so one that only fails under a particular filter is not caught. The checks cannot tell whether a formula is right for your business. Data checks are skipped for DirectQuery models and for files that contain no data.

## Reading the data quality results

The status is **Ready**, **Review needed** (there are warnings) or **Not ready** (something failed). The score is out of 100.

| Check | Warning | Failed |
|---|---|---|
| Missing values | A used column is 5% or more blank | A used column is completely blank |
| Duplicate rows | Any row repeats another, ignoring unique ID columns | 5% or more of the rows |
| Missing dates | A daily table has gaps, other than regular weekends | |
| Out of date | A daily table ends more than 7 days before the others | |
| Unlikely dates | Before 1950, or more than 10 years ahead | |
| Row count | Down 20% or more, or doubled, since the last check | Down 50% or more, or no rows |
| Data types | A text column of numbers or dates holds values that do not fit | |
| Matching keys | Rows with a blank key, or no match in a related table | |

History is kept in `%LOCALAPPDATA%\pbidoc\history.db`, by file name, so keep the same name when you check a newer version of a report. It holds scores and row counts, not data from your reports. Delete the file to start again. Set `PBIDOC_HISTORY` to keep it elsewhere.

## Reading the unused fields list

- **Potentially unused:** nothing refers to it.
- **Only used by unused items:** for example, a column used only by a measure that is itself unused.

The report is read from its last saved version, so save before running. The tool cannot see other reports, Excel workbooks or queries that use the same model. Check those before deleting anything.

Hidden date tables that Power BI creates automatically are counted but not documented.

## Naming rules

A rules file needs only the settings you want to change. These are the defaults:

```json
{
  "extra_spaces": true,
  "technical_prefix": ["dim", "fact", "fct", "tbl", "vw", "stg", "src"],
  "underscore": true,
  "camel_case": true,
  "default_name": true,
  "starts_lowercase": true,
  "measure_matches_column": true,
  "ignore_hidden": true
}
```

## Tests

```powershell
.\.venv\Scripts\python.exe -m pytest
```
