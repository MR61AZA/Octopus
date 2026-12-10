# Home energy dashboard

A daily GitHub Action pulls your Octopus Energy smart meter readings and tariff rates, then publishes a dashboard to GitHub Pages.

- Daily use (kWh) and daily cost (£, with standing charges and VAT) for electricity and gas
- 30 days, 90 days or 12 months view
- Half-hourly electricity for the last 7 days, plus your unit rate if it changes through the day (Agile, Go, etc.)
- Meter numbers and tariffs are found from your account automatically, including tariff switches

## What you need

From octopus.energy/dashboard/new/accounts/personal-details/api-access (signed in as a normal customer):

- Your API key (starts `sk_live_`)
- Your account number (`A-XXXXXXXX`)

## Setup (works from Safari on iPhone)

1. Create a new repository on GitHub and upload these files, keeping the folders (`.github/workflows/update.yml`, `scripts/fetch_octopus.py`, `index.html`).
2. **Settings > Secrets and variables > Actions > New repository secret**. Add:
   - `OCTOPUS_API_KEY` = your key
   - `OCTOPUS_ACCOUNT` = your account number
3. **Settings > Pages > Build and deployment > Source**: choose **GitHub Actions**.
4. **Actions** tab > **Update energy data** > **Run workflow**. The first run backfills up to 12 months.
5. Your dashboard is at `https://<your-username>.github.io/<repo-name>/`. It then updates every morning.

## Optional settings

Under **Settings > Secrets and variables > Actions > Variables**:

| Variable | Default | Meaning |
|---|---|---|
| `GAS_UNIT` | `m3` | SMETS2 gas meters report cubic metres. If yours is SMETS1 (reports kWh), set `kwh`. If gas kWh looks about 11 times too high or low against your bill, flip this. |
| `DAYS_BACK` | `3650` | How far back to fetch and show history. Octopus only has readings from when your smart meter started sending them, so the default means "as far back as possible". Older readings are fetched once and then kept. |

## Privacy

On a free GitHub account, Pages needs a **public** repository, so anyone with the link can see your usage, including when the house is empty. Your API key, account number and meter numbers are never written to the repo or the page. If that matters, make the repo private (Pages from a private repo needs GitHub Pro) or don't enable Pages and open `index.html` locally.

## Limits

- Economy 7 (two-rate) unit costs are not calculated, because night hours vary by meter. Standing charges still are.
- Solar export is not included yet.
- Readings normally arrive the day after, so "last full day" is usually yesterday.
