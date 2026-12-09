# B2B Pendency dashboard refresh: setup and run

This replaces the manual refresh (Zoho export → delete the old chunk folder in Supabase → upload through the
dashboard) with one script.

Files (keep them all in one folder, for example `C:\Users\Gowri Shankar\Reports\b2b\automation`):

| File | What it does |
|---|---|
| `refresh_b2b.py` | The automation: Zoho export, build, publish |
| `refresh_b2b.example.ini` | Settings template. Copy it to `refresh_b2b.ini` and fill it in |
| `refresh_b2b.ini` | Your settings, including the Zoho secret. **Never commit or share it** (it is git-ignored) |
| `run_refresh.bat` | Double-click to run. Also what Windows Task Scheduler runs |

The script needs only `requests`, which comes with Anaconda. Nothing to `pip install`.

## What it does

1. **Exports the data from Zoho Analytics** with the API (bulk export to CSV), into `downloads\`.
   Exports older than 7 days are deleted.
2. **Builds the dashboard data** from the CSV, exactly like the dashboard's "Browse file" button: same columns,
   same grouping by LR / ageing / stage / status / mode / client / lane, same compressed parts.
   It also records each DC's zone (from `dest_zone` and `Current_Location_Zone`), which the dashboard's
   "7. Where to focus" speedometers use to split lanes into intra-zone / inter-zone lane types.
   (Checked: on the 176,608-row file, all 36 parts are byte-for-byte identical to what the dashboard makes.)
3. **Publishes it to Supabase**, the same way the dashboard does:
   - uploads the parts into a new folder like `u1796109761128_ab12c` in bucket `b2b-pendency`;
   - records the upload in table `b2b_pendency_uploads` (this is what makes the dashboard show it);
   - deletes uploads older than the latest two (the new one and the previous one), like the dashboard does.

   **The `remarks` folder is never touched.** The script only deletes files named `u<digits>_<letters>/p<digits>.bin`
   and refuses anything else, even if asked.
   New data is uploaded *before* old data is deleted, so the dashboard is never empty. If the upload fails halfway,
   the partly-uploaded folder is removed and the dashboard keeps showing the previous data.
4. Writes a line to the dashboard's Activity log (`Auto refresh (script)`).

It uses the dashboard's public key (the one already in `index.html`), so no Supabase secret key or sign-in is needed.

## Run it

Anaconda Prompt:

```
cd "C:\Users\Gowri Shankar\Reports\b2b\automation"
python refresh_b2b.py --dry-run          # export + build, show counts, publish nothing
python refresh_b2b.py                    # real run
```

Or double-click `run_refresh.bat`. A log of every run is saved in `logs\` (kept 30 days).

Before the Zoho setup is done, or if Zoho is down, publish a CSV you exported by hand:

```
python refresh_b2b.py --csv "C:\Users\Gowri Shankar\Downloads\Critical Logistics Pendency.csv" --dry-run
python refresh_b2b.py --csv "C:\Users\Gowri Shankar\Downloads\Critical Logistics Pendency.csv"
```

Options:
- `--dry-run`: do everything except publishing. Also shows what the dashboard shows right now.
- `--csv FILE`: skip Zoho and use this file.
- `--download-only`: only export from Zoho (to compare with a manual export).
- `--clean-orphans`: also delete leftover upload folders that no upload record uses (for example from a failed
  browser upload). Only `u…_…` folders; `remarks` and anything else is listed as "keeping" and left alone.
  Try it with `--dry-run` first.
- `--keep N`: keep N uploads instead of 2.

Safety check: if the file has fewer than `min_rows` rows (default 1,000), nothing is published, so a broken or
empty Zoho export can't wipe the dashboard.

## One-time Zoho setup

The script reads Zoho with an API token instead of a browser. This works with Google SSO accounts, because no
password is involved. Do this signed in as the Zoho account that can open the Critical Logistics Pendency
dashboard (`gowri.shankar@shadowfax.in`).

1. **Create a Self Client.** Open <https://api-console.zoho.in> → *Add Client* → *Self Client* → *Create*.
   (If your Zoho address is zoho.com, use api-console.zoho.com and change both URLs in the .ini.)
   If the API console says access is restricted, your Zoho org admin has to allow it.
2. Copy `refresh_b2b.example.ini` to `refresh_b2b.ini`. From the *Client Secret* tab, paste the **Client ID**
   and **Client Secret** into `refresh_b2b.ini`.
3. **Generate a code.** In the *Generate Code* tab:
   - Scope: `ZohoAnalytics.data.read,ZohoAnalytics.metadata.read`
   - Time duration: 10 minutes. Description: `B2B refresh`. Press *Create* and copy the code.
4. Within those 10 minutes, run:
   ```
   python refresh_b2b.py --zoho-setup 1000.xxxxxxxx.yyyyyyyy
   ```
   This saves a long-lived refresh token in `refresh_b2b.ini`. You don't need to repeat it unless the token is
   revoked (for example if the Self Client is deleted).
5. **Find the data behind the dashboard.** "View Underlying Data" on a dashboard has no API, so the script
   exports the table or query table that the *Grand Summary Total* pivot is built on:
   ```
   python refresh_b2b.py --zoho-list
   ```
   lists every view in the workspace with its id and type. Find the pivot, then
   ```
   python refresh_b2b.py --zoho-view-info <pivot viewId>
   ```
   shows the table(s) it uses. Put that table's or query table's id in `view_id`.
6. **Check it matches.** Run `python refresh_b2b.py --dry-run` and compare the row count with a manual export
   (about 160k). If the pivot has filters, the API export has more rows. Add the filter as `criteria` in the .ini,
   or write a `sql_query` instead of `view_id`. The CSV must have these columns (same names as the manual export):
   `lor_number, Ageing, Current_Liablity, Lr_status, mode, Client, origin_dc, Destination_dc`. The script stops with
   a clear message if any are missing.

Zoho limits API use per day according to your plan. One export a day uses very little of it.

## Schedule it (Windows Task Scheduler)

1. Start → *Task Scheduler* → *Create Basic Task…* → name `B2B pendency refresh`.
2. Trigger: *Daily*, at the time you want.
3. Action: *Start a program*.
   - Program/script: the full path of `run_refresh.bat`
   - Add arguments: `--scheduled`  (so the window closes by itself)
   - Start in: the automation folder
4. Finish. To test it, right-click the task → *Run*, then look at the newest file in `logs\`.

The PC must be on and you must be signed in at that time. (Choosing *Run whether user is logged on or not* in the
task's properties also works, but then Windows asks for your Windows password.)
