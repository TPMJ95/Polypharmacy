# Structured Medication Reviews

A Unity Insights dashboard showing recorded structured medication review (SMR) appointments in general practice across England from April 2025 onwards.

- [Open the dashboard](https://tpmj95.github.io/Polypharmacy/)
- [Download the practice-level CSV](https://tpmj95.github.io/Polypharmacy/smr-data.csv)

The dashboard asks for a shared access code. Contact Unity Insights for access.

## Using the dashboard

Filter by reporting month, Health Innovation Network (HIN) or integrated care board (ICB). Use the map to compare ICBs and switch the table between practice, ICB and HIN views. The table shows figures for the selected months, with financial year-to-date figures in brackets.

- **SMR activity** counts recorded review appointments across all appointment statuses.
- **SMRs per 100 registered patients** uses the average registered population across the selected months. Select **Registered population → Aged 65+** to see all recorded SMRs per 100 registered patients aged 65 and over.
- **SMRs per 100 appointments** divides recorded SMRs by all recorded appointments in the selected period and multiplies by 100.
- **Estimated medicines savings** applies £131 per recorded review, assuming each review took place. The estimate covers the first 12 months after each review, before delivery costs. [iSIMPATHY evaluation](https://d2wlgyamep3yex.cloudfront.net/uploads/iSIMPATHY_Evaluation_report_ver8_online.pdf)

## Data sources

- NHS England appointments data, Annex 1 practice-level CSV. [Appointments in General Practice](https://digital.nhs.uk/data-and-information/publications/statistical/appointments-in-general-practice)
- NHS England monthly registration data, using the female and male GP practice files by single year of age. [Patients Registered at a GP Practice](https://digital.nhs.uk/data-and-information/publications/statistical/patients-registered-at-a-gp-practice)

## Monthly refresh

1. Open both NHS England releases for the month you want to add. Copy the direct download links for the **Annex 1 practice-level appointments ZIP** and the **female and male GP practice single-year-of-age files**.
2. In GitHub, go to **Actions → Refresh dashboard → Run workflow** and select `main`.
3. Tick **Download the selected NHS month before publishing**, enter the reporting month as `YYYY-MM` and paste the three download links.
4. Click **Run workflow**. The build job updates the dashboard and creates `smr-data.csv`. The deployment job publishes both files to GitHub Pages.

To republish the data already in `index.html`, run the workflow with **Download the selected NHS month before publishing** unticked.

## Repository files

| File | Purpose |
| --- | --- |
| `index.html` | Standalone dashboard with embedded data |
| `Refresh_SMR_Dashboard.py` | Updates the dashboard from NHS England releases and exports the CSV |
| `.github/workflows/refresh-dashboard.yml` | Builds and publishes the dashboard and CSV |

To export the embedded data locally, run the following from the repository folder.

```sh
python Refresh_SMR_Dashboard.py index.html --export-csv smr-data.csv
```
