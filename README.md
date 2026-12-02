# Foreign Policy Bill Tracker

Every morning, this project checks Congress.gov for foreign policy legislation in the 119th Congress and adds new matches to a Notion database. It runs on GitHub Actions, so nothing needs to stay on your computer.

## What it tracks

A bill or resolution is added when **both** of these are true:

1. **It matches a keyword.** The defaults are `foreign affairs`, `foreign policy` and `foreign relations`. The script looks in three places:
   - the bill's title
   - the text of its latest action
   - the names of committees it was referred to (for example the House **Foreign Affairs** Committee or the Senate **Foreign Relations** Committee)
2. **Congress acted on it on or after the start date** (default `2026-01-01`). This keeps bills introduced in 2026, plus older bills (say, introduced in 2025) that had an action in 2026. A bill that was only edited behind the scenes, such as a new summary, is skipped.

Bills already in your database are skipped, matched by the **Bill No.** column. Existing rows are never changed, so **Latest Action** and **Status** are a snapshot from the day the bill was added.

**Status** is worked out from the bill's full action history and can hold several tags. A bill that became law is tagged `Passed House`, `Passed Senate`, `To President` and `Became Law`.

## One-time setup (about 10 minutes)

### 1. Your Notion database
It needs these columns, spelled exactly like this:

| Column | Type |
|---|---|
| Title | Title |
| Bill No. | Text |
| Date | Date |
| Latest Action | Text |
| Status | Multi-select |
| Link | Text (a URL column also works) |

### 2. A Notion integration
1. Go to <https://www.notion.so/profile/integrations> and create a new **internal** integration.
2. Under *Capabilities*, turn on **Read content**, **Insert content** and **Update content**.
3. Copy the **Internal Integration Secret**. This is your `NOTION_TOKEN`.
4. Open your database in Notion, click **...** (top right) > **Connections** > add your integration. **Without this step Notion will say it cannot find the database.**

### 3. Your database ID
Open the database as a full page and copy its link. The ID is the 32-character code before `?v=`:

`https://www.notion.so/yourworkspace/`**`0123456789abcdef0123456789abcdef`**`?v=...`

You can paste the whole link or just the code.

### 4. A Congress.gov API key
Request one at <https://api.congress.gov/sign-up/>. It is free and emailed to you.

### 5. Put the project on GitHub and add your keys
1. Create a new GitHub repository and upload everything in this folder. Keep the `.github` folder, because that is where the schedule lives.
2. In the repository go to **Settings > Secrets and variables > Actions**.
3. Under **Secrets**, click *New repository secret* and add:
   - `CONGRESS_API_KEY`: your Congress.gov key
   - `NOTION_TOKEN`: your Notion integration secret
4. Add the database ID in either of two ways:
   - Under **Variables**, add `NOTION_DATABASE_ID`. This is the simplest option, since the ID is not really secret.
   - Or add it as a secret with the same name.

The keys live only in GitHub's secrets, never in the code.

### 6. Try it
1. Open the **Actions** tab, choose **Track foreign policy bills**, click **Run workflow**, and tick **Dry run**.
2. When it finishes, open the run. The table on its page lists the bills that would be added, and why each matched. Nothing is written to Notion.
3. Run it again with Dry run unticked to fill your database. The first run adds many bills and takes a few minutes. After that, daily runs only add new ones.

## Running it by hand

On the **Actions** tab, click **Run workflow**. You can change:

- **Keywords**: comma-separated, for example `foreign affairs, sanctions, NATO`
- **Start date**: `YYYY-MM-DD`
- **Dry run**: list matches without writing to Notion

Scheduled runs use the defaults. To change them permanently, edit `DEFAULT_KEYWORDS` and `DEFAULT_START_DATE` at the top of `track_bills.py`. To change the time, edit the `cron` line in `.github/workflows/track-bills.yml`. Times there are in UTC.

## Running it on your own computer (optional)

```bash
pip install -r requirements.txt
export CONGRESS_API_KEY=your-key
python track_bills.py --dry-run                      # no Notion needed
python track_bills.py --dry-run --keywords "sanctions, NATO" --start-date 2026-06-01

export NOTION_TOKEN=your-token
export NOTION_DATABASE_ID=your-database-id
python track_bills.py                                # writes to Notion
```

## If something goes wrong

Errors are written in plain English and say how to fix them. The most common ones:

| Message says | Fix |
|---|---|
| `CONGRESS_API_KEY is empty or missing` | Add the secret in GitHub. The name must match exactly. |
| `Congress.gov rejected your API key` | Re-copy the key from the email, with no spaces or quotes. |
| `Notion could not find your database` | Share the database with your integration (setup step 2.4). |
| `Your Notion database does not match` | Rename or retype the listed columns. |

GitHub switches off scheduled workflows in a repository with no activity for 60 days. If the morning run stops, open the Actions tab and click **Enable workflow**.

## Notes

- Congress.gov allows 5,000 requests per hour per key. A normal daily run uses a few hundred.
- Keyword matching is a plain, case-insensitive text match. Congress.gov has no full-text search through its API, so a bill whose only mention of a keyword is deep in its text is not found. Add more keywords to widen the net.
