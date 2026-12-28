# Firebase Customer Provisioning

Creates and configures a Firebase project per customer: project, APIs, service-account key, Anonymous and Google sign-in, authorized domains, Realtime Database and web app config.

## Prerequisites

- Python 3.9+ (packages install themselves into `.venv` on first run)
- Google Cloud CLI (`gcloud`)
- Google Chrome (set `CHROME_PATH` if it is not in the standard location)
- A clone of your configurator repo, if you want web configs written into it

## Quick start

```bash
python3 firebase_automation.py
```

The first run asks for your settings, explaining each one, then asks for the customer's details.

## 1. Your settings (once)

```bash
python3 firebase_automation.py configure
```

This asks for your configurator URL, repo folder, master database URL and key path, region and naming. Answers are saved to `.env`. Environment variables override `.env`. `.env.example` lists every setting. Run `configure` again to change answers.

## 2. Master database (required, once)

It records each provisioning step under `/customer_onboarding/{customer}/steps/`.

1. Create your own Firebase project with a Realtime Database.
2. In Project settings, Service accounts, generate a private key and store it outside any git repo.
3. Give its path as `MASTER_KEY_PATH` and the database URL as `MASTER_RTDB_URL`.

## 3. Set up a customer

```bash
python3 firebase_automation.py setup
```

It asks for the customer's Gmail, name, project ID, region and extra domain. On the first run for a Gmail, sign in once in the `gcloud` browser window and once in the Chrome window.

The script lists the existing projects on that Gmail. To resume a failed run, enter its number or project ID. A blank answer creates a new project, which counts toward Google's project limit for the account.

Every step checks Google first. Steps already done are skipped, and new ones are checked after they run, so running again with the same project continues where it stopped.

## Output

| Item | Location |
| :--- | :--- |
| Service-account key (secret) | `KEY_OUTPUT_DIR` |
| Web app config | `REPO_DIR/CONFIG_OUTPUT_PATH`, or `KEY_OUTPUT_DIR` if no repo is set |

Make your configurator load the web config file. The script writes it but does not change your app code, commit or push.

## Limits

- The Gmail account must already exist.
- The database is created with no data and no custom security rules. Set the rules your app needs before use.
- `interactive` mode (existing project, service-account key) configures auth through the API, which needs billing on that project.
- Console steps depend on the Firebase console layout. If a click fails, check `selenium_shots/`.

## Security

Keep `.env`, `keys/` and `.chrome-profile/` private. The last one holds a signed-in Google session. `.gitignore` excludes all three. Only configure accounts you are authorized to use.
