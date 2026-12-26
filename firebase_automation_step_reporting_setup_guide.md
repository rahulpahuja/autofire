# Automated Firebase Provisioning Guide

> Settings and usage have changed: follow [SETUP_GUIDE.md](SETUP_GUIDE.md). Names, URLs and file locations below that differ from it are outdated.

Give the tool a Gmail address and it creates and configures a Firebase project owned by that account: project, Firebase, APIs, a service-account key, Anonymous + Google sign-in, the authorized domain `confiweb.netlify.app`, and a Realtime Database. Everything runs on the free Spark plan; no billing account is needed.

---

## 1. Files

| File | Purpose |
| :--- | :--- |
| `firebase_automation.py` | The whole automation in one file: Gmail sign-in through `gcloud`, project provisioning, the Selenium console steps (terms and auth providers), and an interactive mode. |
| `<project-id>-service-account.json` | Output: the service-account key generated for the new project. Treat it as a secret. |
| `.venv/` | Created automatically on first run; holds `google-auth`, `requests`, `selenium`. |
| `.chrome-profile/` | Dedicated Chrome profile that keeps your Google sign-in between runs. |

---

## 2. Prerequisites

- **Python 3.9+**. Nothing to install by hand: on first run the script creates `.venv`, installs its own packages and restarts itself inside it (Homebrew Python blocks system-wide `pip install`).
- **Google Cloud CLI** (`gcloud`) installed.
- **Google Chrome** installed at `/Applications/Google Chrome.app`.
- **A Gmail account** that already exists and has opened the Google Cloud console at least once.

---

## 3. Run

```bash
python3 firebase_automation.py setup you@gmail.com
```

Options: `--project-id quickrestowebproject` (default), `--name QuickRestoWebProject`, `--region us-central1`.

Other commands:

| Command | Purpose |
| :--- | :--- |
| `python3 firebase_automation.py consent PROJECT_ID` | Add Firebase to an existing Cloud project through the console, accepting the terms. Use it for an account that has never used Firebase. |
| `python3 firebase_automation.py interactive` | Prompted mode for an existing project (see section 6). |

From Python:

```python
from firebase_automation import setup_account

result = setup_account("you@gmail.com")
# {"project_id": ..., "key_file": ..., "database_url": ..., "authorized_domains": [...]}
```

Project IDs must be 6–30 characters, lowercase letters/digits/hyphens, and globally unique. Uppercase input is lowercased automatically.

### A new project for each customer

Run `setup` with the customer's Gmail and a new project ID. Each run creates a separate project, owned by that Gmail, with its own key file (`<project-id>-service-account.json`):

```bash
python3 firebase_automation.py setup customer@gmail.com --project-id customer-project-id --name "Customer Name"
```

Each new Gmail needs the one-time `gcloud` and Chrome sign-ins below. Re-running with the same project ID is safe and only fills in what is missing.

### What it does not do

It does **not** create the Gmail account itself. The account must already exist: Google requires the account owner to verify a phone number by SMS during sign-up, and that step cannot be automated. To onboard a customer who has no Gmail yet, have them create one first, then run `setup` with their address.

### One-time manual steps (per Gmail account, first run only)

1. **`gcloud` sign-in:** a browser opens; pick the account and click **Allow**.
2. **Chrome sign-in:** the console step opens a normal Chrome window. Sign in to the same account once. The session is saved in `.chrome-profile/`, so later runs need nothing.

Google rejects sign-in inside browsers launched by automation, so Chrome is started normally and Selenium attaches to it afterwards.

---

## 4. What it does

| Step | How | Result |
| :--- | :--- | :--- |
| Authenticate | `gcloud` access token for the Gmail | Signed in as the account |
| `01b_create_project` | Cloud Resource Manager, Service Usage, Firebase Management APIs | Project created, APIs enabled, Firebase added, service account `firebase-automation` created with Firebase Auth Admin, Realtime Database Admin and Service Usage Consumer roles, key downloaded |
| Auth (console) | Selenium on the Firebase console | Anonymous and Google sign-in enabled, support email set, `confiweb.netlify.app` authorized |
| `04_create_realtime_database` | Firebase Realtime Database Management API | `https://<project-id>-default-rtdb.firebaseio.com` |

The Firebase/Analytics terms are accepted through the console, on behalf of the signed-in account, the first time Firebase is added.

The auth step uses the console because Google's Identity Platform API requires a billing account; the console's Authentication screen does not. Interactive mode still uses the API for auth and therefore needs billing on the target project.

Re-running is safe: existing projects, keys, providers, domains and databases are detected and skipped.

---

## 5. Optional: audit logging to a master project

The automation can record each step to a central Firebase Realtime Database. It is skipped automatically when the master key file is missing.

1. Create a master Firebase project with a Realtime Database and a service account with **Firebase Realtime Database Admin**; download its key.
2. Set these at the top of `firebase_automation.py`:
   ```python
   MASTER_PROJECT_ID = "your-master-firebase-project"
   MASTER_KEY_PATH = "master-service-account.json"
   MASTER_RTDB_URL = "https://your-master-firebase-project-default-rtdb.firebaseio.com"
   ```

Steps are written to `/customer_onboarding/{customer_slug}/steps/{step_name}` with `step_state` = `RUNNING`, `SUCCESS` or `FAILED` (plus error details).

---

## 6. Interactive mode (existing projects)

```bash
python3 firebase_automation.py interactive
```

Prompts for customer name, project ID, path to a service-account key with `roles/firebaseauth.admin`, `roles/firebasedatabase.admin` and `roles/serviceusage.serviceUsageConsumer`, an optional extra domain, and the database region. Answer `y` to "Create this project if it doesn't exist?" to create it first (the key must be allowed to create projects).

---

## 7. Troubleshooting

| Symptom | Cause / fix |
| :--- | :--- |
| `externally-managed-environment` | Handled automatically: the script builds and uses its own `.venv`. If it persists, delete `.venv` and run again. |
| `403 ... requires a quota project` / `Service Usage API has not been used` | Fixed in the current script (calls are billed to the new project after it is created). Re-run. |
| `UREQ_TOS_NOT_ACCEPTED` (terms of service must be accepted) | The account hasn't completed Google's consent flow. The console step handles this; if it persists, add Firebase to the project once by hand at console.firebase.google.com. |
| `BILLING_NOT_ENABLED` | Identity Platform API needs billing. Use the `setup` command (console auth) instead of the API auth steps. |
| "This browser or app may not be secure" | Sign in through the Chrome window the script opens, not a Selenium-launched one. Don't remove the attach-to-Chrome approach. |
| `CONFIGURATION_NOT_FOUND` | Authentication was never initialized on the project; the console step does this. |
| `Default database ... should be '<id>-default-rtdb'` | Database ID must be `<project-id>-default-rtdb` (already handled). |
| Console step fails on a click | Google changed the page layout. Check the `selenium_shots/` screenshots and update the selectors in the console section of `firebase_automation.py`. |

---

## 8. Security notes

- `<project-id>-service-account.json` grants admin access to the project. Keep it out of git and shared folders.
- `.chrome-profile/` holds a signed-in Google session. Delete it to sign out.
- Only run this against accounts you own or are authorized to configure.
